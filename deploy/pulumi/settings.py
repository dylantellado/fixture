"""The stack's settings, read once from Pulumi config (Pulumi.<stack>.yaml).

The names match deploy/config.sh, so Pulumi and the shell scripts manage the same objects. Nothing
here is secret: the two Kubernetes Secrets stay with deploy/setup_cluster.sh (docs/deployment.md,
"Provision with Pulumi").
"""

import re
from dataclasses import dataclass

import pulumi

COMMIT_TAG = re.compile(r"[0-9a-f]{12}")  # images are tagged with the commit's first 12 characters


@dataclass(frozen=True)
class Settings:
    project: str
    region: str
    cluster: str = "fixture-cluster"
    namespace: str = "fixture"
    repository: str = "fixture"
    static_ip_name: str = "fixture-ip"
    host_suffix: str = "sslip.io"
    host: str | None = None  # a real domain instead of <ip-with-dashes>.sslip.io
    gke_sa_id: str = "fixture-gke"
    tuning_sa_id: str = "fixture-tuning"
    cluster_deletion_protection: bool = True
    deploy_app: bool = True  # False: infrastructure only (the first `pulumi up` in a new project)
    image_tag: str | None = None
    classifier_image: str | None = None

    @property
    def registry(self) -> str:
        return f"{self.region}-docker.pkg.dev/{self.project}/{self.repository}"

    @property
    def gke_sa_email(self) -> str:
        return f"{self.gke_sa_id}@{self.project}.iam.gserviceaccount.com"

    @property
    def tuning_sa_email(self) -> str:
        return f"{self.tuning_sa_id}@{self.project}.iam.gserviceaccount.com"

    def check(self) -> None:
        """Fail before anything is planned if the app's images aren't pinned."""
        if not self.deploy_app:
            return
        if not self.image_tag or not COMMIT_TAG.fullmatch(self.image_tag):
            raise ValueError(
                "set fixture:image_tag to a 12-character commit whose images exist in Artifact Registry "
                "(deploy/build_images.sh --tag <commit>), or fixture:deploy_app to false"
            )
        if not self.classifier_image:
            # Never a default: only the ML gate changes the classifier (docs/ml_workflow.md), so
            # Pulumi must apply exactly the image that is running.
            raise ValueError(
                "set fixture:classifier_image to the image the cluster runs: kubectl -n fixture get "
                "deployment classifier -o jsonpath='{.spec.template.spec.containers[0].image}'"
            )


def load() -> Settings:
    """Read the settings from the stack's config (`fixture:` keys; project and region from `gcp:`)."""
    config = pulumi.Config()  # the "fixture" project's keys
    gcp = pulumi.Config("gcp")
    defaults = Settings(project="", region="")

    def text(key: str, default: str | None) -> str | None:
        return config.get(key) or default

    def flag(key: str, default: bool) -> bool:
        value = config.get_bool(key)
        return default if value is None else value

    settings = Settings(
        project=gcp.require("project"),
        region=gcp.require("region"),
        cluster=text("cluster", defaults.cluster),
        namespace=text("namespace", defaults.namespace),
        repository=text("repository", defaults.repository),
        static_ip_name=text("static_ip_name", defaults.static_ip_name),
        host_suffix=text("host_suffix", defaults.host_suffix),
        host=text("host", None),
        gke_sa_id=text("gke_sa_id", defaults.gke_sa_id),
        tuning_sa_id=text("tuning_sa_id", defaults.tuning_sa_id),
        cluster_deletion_protection=flag("cluster_deletion_protection", True),
        deploy_app=flag("deploy_app", True),
        image_tag=text("image_tag", None),
        classifier_image=text("classifier_image", None),
    )
    settings.check()
    return settings
