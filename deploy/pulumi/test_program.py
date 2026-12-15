"""Tests for the Pulumi program, with Pulumi's mocks: no Google Cloud, no cluster, no pulumi CLI.

They check what matters for trust: the same names and roles as the shell scripts (no wider role),
every deploy/k8s/ placeholder filled as render_manifests.sh fills it, and the classifier's image
left to the ML gate.
"""

import json
from pathlib import Path

import pulumi
import pytest
import yaml


class Mocks(pulumi.runtime.Mocks):
    def __init__(self):
        self.created = []  # (type, name, inputs) for every resource the program declares

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.created.append((args.typ, args.name, args.inputs))
        outputs = dict(args.inputs)
        if args.typ == "gcp:compute/globalAddress:GlobalAddress":
            outputs["address"] = "34.107.217.80"
        if args.typ == "gcp:serviceaccount/account:Account":
            email = f"{args.inputs['accountId']}@fixture-ac215-96dhbm.iam.gserviceaccount.com"
            outputs.update(email=email, name=f"projects/fixture-ac215-96dhbm/serviceAccounts/{email}")
        if args.typ == "gcp:container/cluster:Cluster":
            outputs.update(endpoint="10.0.0.1", masterAuth={"clusterCaCertificate": "Y2E="})
        return f"{args.name}-id", outputs

    def call(self, args: pulumi.runtime.MockCallArgs):
        # ConfigGroup asks the Kubernetes provider to parse the YAML; PyYAML stands in for it.
        if args.token == "kubernetes:yaml:decode":
            return {"result": [doc for doc in yaml.safe_load_all(args.args["text"]) if doc]}
        return {}


MOCKS = Mocks()
pulumi.runtime.set_mocks(MOCKS, project="fixture", stack="dev", preview=False)

import application  # noqa: E402  (after set_mocks, as Pulumi's testing guide requires)
import infrastructure  # noqa: E402
import manifests  # noqa: E402
from settings import Settings  # noqa: E402

PROJECT = "fixture-ac215-96dhbm"
GKE_SA = f"fixture-gke@{PROJECT}.iam.gserviceaccount.com"
RUNNING_CLASSIFIER = f"us-east1-docker.pkg.dev/{PROJECT}/fixture/classifier:aaaaaaaaaaaa"
SETTINGS = Settings(project=PROJECT, region="us-east1", image_tag="0123456789ab",
                    classifier_image=RUNNING_CLASSIFIER)


def resolved(output):
    """The value of a Pulumi Output in a mocked run."""
    box = []

    @pulumi.runtime.test
    def wait():
        return pulumi.Output.from_input(output).apply(box.append)

    wait()  # returns once every pending Pulumi call (here, the apply) has finished
    return box


@pulumi.runtime.test
def declare():
    infra = infrastructure.create(SETTINGS)
    host = application.public_host(SETTINGS, infra)
    application.create(SETTINGS, infra, host)
    return host.apply(HOSTS.append)


HOSTS = []


@pytest.fixture
def program():
    """Run the whole program once against the mocks; the decorator waits for every resource."""
    MOCKS.created.clear()
    HOSTS.clear()
    declare()
    return MOCKS.created


# --- Settings ---------------------------------------------------------------------------------------

def test_names_match_deploy_config():
    config = (Path(__file__).parent.parent / "config.sh").read_text()
    for value in ("fixture-cluster", "fixture-ip", "us-east1", PROJECT, "sslip.io"):
        assert value in config
    assert SETTINGS.registry == f"us-east1-docker.pkg.dev/{PROJECT}/fixture"
    assert SETTINGS.gke_sa_email == GKE_SA


@pytest.mark.parametrize("tag", [None, "main", "0123456789abcdef", "0123456789AB"])
def test_image_tag_must_be_a_commit(tag):
    with pytest.raises(ValueError, match="image_tag"):
        Settings(project=PROJECT, region="us-east1", image_tag=tag, classifier_image=RUNNING_CLASSIFIER).check()


def test_classifier_image_has_no_default():
    with pytest.raises(ValueError, match="classifier_image"):
        Settings(project=PROJECT, region="us-east1", image_tag="0123456789ab").check()


def test_infrastructure_only_needs_no_images():
    Settings(project=PROJECT, region="us-east1", deploy_app=False).check()


def test_load_reads_stack_config():
    import settings as stack_settings

    pulumi.runtime.set_all_config({
        "gcp:project": PROJECT, "gcp:region": "us-east1",
        "fixture:image_tag": "0123456789ab", "fixture:classifier_image": RUNNING_CLASSIFIER,
        "fixture:cluster_deletion_protection": "false",
    })
    try:
        loaded = stack_settings.load()
    finally:
        pulumi.runtime.set_all_config({})
    assert loaded.project == PROJECT and loaded.cluster == "fixture-cluster"
    assert loaded.image_tag == "0123456789ab" and loaded.classifier_image == RUNNING_CLASSIFIER
    assert loaded.cluster_deletion_protection is False and loaded.deploy_app is True


# --- Manifests ---------------------------------------------------------------------------------------

VALUES = manifests.placeholder_values(project=PROJECT, registry=SETTINGS.registry, tag="0123456789ab",
                                      classifier_image=RUNNING_CLASSIFIER, gke_sa=GKE_SA,
                                      static_ip_name="fixture-ip")


def test_every_placeholder_in_render_manifests_is_known():
    script = (Path(__file__).parent.parent / "render_manifests.sh").read_text()
    sed_lines = [line for line in script.splitlines() if '-e "s|' in line]
    in_script = {p for line in sed_lines for p in manifests.PLACEHOLDER.findall(line)}
    assert in_script == set(VALUES) | {manifests.HOST}


def test_render_fills_everything_but_the_host():
    for path in manifests.app_files():
        text = manifests.render(path, VALUES)
        assert set(manifests.PLACEHOLDER.findall(text)) <= {manifests.HOST}, path.name
    assert f"image: {SETTINGS.registry}/api:0123456789ab" in manifests.render(manifests.K8S_DIR / "api.yaml", VALUES)
    assert f"image: {RUNNING_CLASSIFIER}" in manifests.render(manifests.K8S_DIR / "classifier.yaml", VALUES)


def test_render_refuses_an_unknown_placeholder(tmp_path):
    path = tmp_path / "x.yaml"
    path.write_text("# __IGNORED__ in a comment is fine\nname: __NEW_THING__\n")
    with pytest.raises(ValueError, match="__NEW_THING__"):
        manifests.render(path, VALUES)


def test_jobs_and_namespace_are_not_in_the_app_group():
    names = [p.name for p in manifests.app_files()]
    assert "namespace.yaml" not in names and "rag-index.yaml" not in names
    assert {"api.yaml", "classifier.yaml", "frontend.yaml", "ingress.yaml", "configmap.yaml"} <= set(names)


def test_fill_host_reaches_nested_values():
    obj = {"spec": {"domains": ["__HOST__"]}, "data": {"REDIRECT_URI": "https://__HOST__/auth/callback", "N": 1}}
    manifests.fill_host("34-107-217-80.sslip.io")(obj, pulumi.ResourceOptions())
    assert resolved(obj["spec"]["domains"][0]) == ["34-107-217-80.sslip.io"]
    assert resolved(obj["data"]["REDIRECT_URI"]) == ["https://34-107-217-80.sslip.io/auth/callback"]
    assert obj["data"]["N"] == 1


def test_classifier_image_is_ignored_after_creation():
    opts = pulumi.ResourceOptions()
    manifests.keep_classifier_image({"kind": "Deployment", "metadata": {"name": "classifier"}}, opts)
    assert opts.ignore_changes == ["spec.template.spec.containers[0].image"]
    other = pulumi.ResourceOptions()
    manifests.keep_classifier_image({"kind": "Deployment", "metadata": {"name": "api"}}, other)
    assert not other.ignore_changes


def test_force_apply_adds_the_annotation():
    obj = {"metadata": {"name": "x", "annotations": {"a": "b"}}}
    manifests.force_apply(obj, pulumi.ResourceOptions())
    assert obj["metadata"]["annotations"] == {"a": "b", "pulumi.com/patchForce": "true"}


# --- The whole program --------------------------------------------------------------------------------

def by_type(typ):
    return [(name, inputs) for t, name, inputs in MOCKS.created if t == typ]


def test_infrastructure_names(program):
    (_, cluster), = by_type("gcp:container/cluster:Cluster")
    assert cluster["name"] == "fixture-cluster" and cluster["location"] == "us-east1"
    assert cluster["enableAutopilot"] is True and cluster["deletionProtection"] is True
    (_, repo), = by_type("gcp:artifactregistry/repository:Repository")
    assert repo["repositoryId"] == "fixture" and repo["format"] == "DOCKER"
    (_, address), = by_type("gcp:compute/globalAddress:GlobalAddress")
    assert address["name"] == "fixture-ip"
    assert {inputs["service"] for _, inputs in by_type("gcp:projects/service:Service")} == set(infrastructure.APIS)
    assert HOSTS == ["34-107-217-80.sslip.io"]


def test_no_role_is_wider_than_the_scripts(program):
    project_roles = sorted((inputs["role"], inputs["member"]) for _, inputs in by_type("gcp:projects/iAMMember:IAMMember"))
    assert project_roles == [
        ("roles/aiplatform.user", f"serviceAccount:{GKE_SA}"),
        ("roles/container.developer", f"serviceAccount:fixture-tuning@{PROJECT}.iam.gserviceaccount.com"),
        ("roles/logging.logWriter", f"serviceAccount:{GKE_SA}"),
    ]
    (_, binding), = by_type("gcp:serviceaccount/iAMMember:IAMMember")
    assert binding["role"] == "roles/iam.workloadIdentityUser"
    assert binding["member"] == f"serviceAccount:{PROJECT}.svc.id.goog[fixture/fixture-vertex]"


def test_app_objects_come_from_deploy_k8s(program):
    kinds = {t.split(":")[-1] for t, _, _ in MOCKS.created if t.startswith("kubernetes:")}
    assert {"Namespace", "Deployment", "Service", "ConfigMap", "PersistentVolumeClaim", "HorizontalPodAutoscaler",
            "Ingress", "ServiceAccount", "ManagedCertificate", "FrontendConfig", "BackendConfig"} <= kinds
    deployments = {name for t, name, _ in MOCKS.created if t == "kubernetes:apps/v1:Deployment"}
    assert deployments == {f"fixture/{s}" for s in ("api", "chat", "chromadb", "classifier", "drafter",
                                                   "frontend", "tracker")}
    assert not [name for t, name, _ in MOCKS.created if t == "kubernetes:batch/v1:Job"]
    assert not [name for t, name, _ in MOCKS.created if t == "kubernetes:core/v1:Secret"]


def test_host_and_images_reach_the_cluster(program):
    objects = {(t.split(":")[-1], name): inputs for t, name, inputs in MOCKS.created if t.startswith("kubernetes:")}
    host = "34-107-217-80.sslip.io"
    assert objects["ConfigMap", "fixture/fixture-config"]["data"]["REDIRECT_URI"] == f"https://{host}/auth/callback"
    assert objects["ManagedCertificate", "fixture/fixture-cert"]["spec"]["domains"] == [host]
    ingress = objects["Ingress", "fixture/fixture"]["metadata"]["annotations"]
    assert ingress["kubernetes.io/ingress.global-static-ip-name"] == "fixture-ip"
    containers = objects["Deployment", "fixture/classifier"]["spec"]["template"]["spec"]["containers"]
    assert containers[0]["image"] == RUNNING_CLASSIFIER
    assert objects["Deployment", "fixture/api"]["spec"]["template"]["spec"]["containers"][0]["image"].endswith("/api:0123456789ab")
    assert all(o["metadata"]["annotations"]["pulumi.com/patchForce"] == "true" for o in objects.values() if "metadata" in o)


def test_import_file_matches_the_program():
    """Every resource in import.json is one the program declares, under the same name and type."""
    MOCKS.created.clear()
    pulumi.runtime.test(lambda: infrastructure.create(SETTINGS) and None)()
    declared = {(t, name) for t, name, _ in MOCKS.created}
    resources = json.loads((Path(__file__).parent / "import.json").read_text())["resources"]
    assert {(r["type"], r["name"]) for r in resources} == declared
