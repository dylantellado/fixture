"""The committed deploy/k8s/ YAML with its placeholders filled, as deploy/render_manifests.sh does.

Plain text substitution, so Pulumi applies exactly the YAML that deploy/deploy.sh applies. The one
difference: the hostname comes from the static IP, which Pulumi only knows while it runs, so
__HOST__ is filled later by `fill_host` (a ConfigGroup transformation) instead of here.

Not applied by Pulumi: deploy/k8s/jobs/ (the rag-index Job, which can't be changed in place and needs
the DVC data: `deploy/deploy.sh --index` runs it) and the Secrets (deploy/setup_cluster.sh).
"""

import re
from pathlib import Path

import pulumi

K8S_DIR = Path(__file__).resolve().parent.parent / "k8s"
HOST = "__HOST__"
PLACEHOLDER = re.compile(r"__[A-Z_]+__")


def placeholder_values(*, project: str, registry: str, tag: str, classifier_image: str, gke_sa: str,
                       static_ip_name: str) -> dict[str, str]:
    """The same values render_manifests.sh fills in, except __HOST__."""
    return {
        "__PROJECT_ID__": project,
        "__CLASSIFIER_IMAGE__": classifier_image,
        "__REGISTRY__": registry,
        "__TAG__": tag,
        "__GKE_SA__": gke_sa,
        "__STATIC_IP_NAME__": static_ip_name,
    }


def render(path: Path, values: dict[str, str]) -> str:
    """One manifest file with every placeholder but __HOST__ filled; fails on an unknown one."""
    text = path.read_text()
    for placeholder, value in values.items():
        text = text.replace(placeholder, value)
    # Only uncommented lines matter: YAML comments are dropped when the file is parsed.
    code = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    left = set(PLACEHOLDER.findall(code)) - {HOST}
    if left:
        raise ValueError(f"{path.name}: unfilled placeholders {sorted(left)}")
    return text


def app_files(k8s_dir: Path = K8S_DIR) -> list[Path]:
    """Every manifest Pulumi applies, in a stable order: deploy/k8s/*.yaml except the namespace
    (its own group, applied first) and the jobs/ folder."""
    return sorted(p for p in k8s_dir.glob("*.yaml") if p.name != "namespace.yaml")


def fill_host(host: pulumi.Input[str]):
    """A ConfigGroup transformation that puts the public hostname wherever __HOST__ is: the
    ManagedCertificate's domain and the web app's REDIRECT_URI."""
    host = pulumi.Output.from_input(host)

    def fill(value):
        if isinstance(value, dict):
            return {key: fill(item) for key, item in value.items()}
        if isinstance(value, list):
            return [fill(item) for item in value]
        if isinstance(value, str) and HOST in value:
            return host.apply(lambda h, text=value: text.replace(HOST, h))
        return value

    def transform(obj: dict, opts: pulumi.ResourceOptions) -> None:
        for key in list(obj):
            obj[key] = fill(obj[key])

    return transform


def force_apply(obj: dict, opts: pulumi.ResourceOptions) -> None:
    """Let Pulumi's server-side apply take over fields that `kubectl apply` (deploy.sh, CI) set
    before, instead of stopping with a field-manager conflict."""
    annotations = obj.setdefault("metadata", {}).setdefault("annotations", {}) or {}
    annotations["pulumi.com/patchForce"] = "true"
    obj["metadata"]["annotations"] = annotations


def keep_classifier_image(obj: dict, opts: pulumi.ResourceOptions) -> None:
    """Only the ML gate changes the classifier's image (docs/ml_workflow.md): once the Deployment
    exists, Pulumi never changes its image, whatever fixture:classifier_image says."""
    if obj.get("kind") == "Deployment" and obj.get("metadata", {}).get("name") == "classifier":
        opts.ignore_changes = [*(opts.ignore_changes or []), "spec.template.spec.containers[0].image"]
