"""Google Cloud infrastructure: the same objects deploy/setup_cluster.sh creates (steps 1-6).

APIs, the Artifact Registry repository, the GKE Autopilot cluster, the global static IP, and
Workload Identity for Vertex AI. Same names and roles as the script; no role is wider. IAM uses
`IAMMember`, which adds one member to one role and leaves every other binding alone (like
`gcloud ... add-iam-policy-binding`).

Like deploy/teardown.sh, `pulumi destroy` deletes only the cluster (with the app) and the static IP:
the registry and its images, the service account and the IAM bindings are kept (`retain_on_delete`).
"""

from dataclasses import dataclass

import pulumi
import pulumi_gcp as gcp

from settings import Settings

APIS = [
    "container.googleapis.com",
    "artifactregistry.googleapis.com",
    "compute.googleapis.com",
    "aiplatform.googleapis.com",
    "iamcredentials.googleapis.com",
]

# What the pods that call Vertex AI may do, through the Kubernetes service account fixture-vertex.
# Nothing else: ask before adding a role (CLAUDE.md, "Google access").
GKE_SA_ROLES = ["roles/aiplatform.user", "roles/logging.logWriter"]

# The Kubernetes service account that may act as the Google one (deploy/k8s/serviceaccounts.yaml).
VERTEX_KSA = "fixture-vertex"


@dataclass
class Infrastructure:
    cluster: gcp.container.Cluster
    address: gcp.compute.GlobalAddress
    repository: gcp.artifactregistry.Repository
    gke_sa: gcp.serviceaccount.Account


def create(settings: Settings) -> Infrastructure:
    # 1. APIs. Destroying the stack leaves them on: other parts of the project use them.
    apis = [
        gcp.projects.Service(api, service=api, project=settings.project, disable_on_destroy=False)
        for api in APIS
    ]
    after_apis = pulumi.ResourceOptions(depends_on=apis)
    kept = pulumi.ResourceOptions(retain_on_delete=True)  # survives `pulumi destroy`

    # 2. Artifact Registry repository for every image (created for the classifier in MS3).
    repository = gcp.artifactregistry.Repository(
        "repository",
        repository_id=settings.repository,
        location=settings.region,
        format="DOCKER",
        description="Fixture service images",
        # The cleanup rules src/classifier/cloud/setup.sh set on this shared repository in MS3:
        # keep the 5 newest images of each service, delete the rest after 30 days. Listed here so
        # `pulumi up` keeps them (the first preview against the real project would have removed them).
        cleanup_policies=[
            gcp.artifactregistry.RepositoryCleanupPolicyArgs(
                id="keep-5-newest", action="KEEP",
                most_recent_versions=gcp.artifactregistry.RepositoryCleanupPolicyMostRecentVersionsArgs(keep_count=5)),
            gcp.artifactregistry.RepositoryCleanupPolicyArgs(
                id="delete-old", action="DELETE",
                condition=gcp.artifactregistry.RepositoryCleanupPolicyConditionArgs(tag_state="ANY", older_than="2592000s")),
        ],
        cleanup_policy_dry_run=False,
        opts=pulumi.ResourceOptions.merge(after_apis, kept),
    )

    # 3. GKE Autopilot cluster: Google manages and scales the nodes; Workload Identity is always on.
    # Deletion protection is on by default: `pulumi destroy` needs it turned off first
    # (docs/deployment.md), so a mistaken destroy can't take the live app down.
    cluster = gcp.container.Cluster(
        "cluster",
        name=settings.cluster,
        location=settings.region,
        enable_autopilot=True,
        release_channel=gcp.container.ClusterReleaseChannelArgs(channel="REGULAR"),
        deletion_protection=settings.cluster_deletion_protection,
        opts=after_apis,
    )

    # 4. Global static IP for the load balancer: the app's address (<ip-with-dashes>.sslip.io).
    address = gcp.compute.GlobalAddress("static-ip", name=settings.static_ip_name, opts=after_apis)

    # 5. Workload Identity: fixture-gke@ (Vertex AI user and log writer only), which the
    # Kubernetes service account <namespace>/fixture-vertex may act as. No key files.
    gke_sa = gcp.serviceaccount.Account(
        "gke-sa",
        account_id=settings.gke_sa_id,
        display_name="Fixture on GKE (Vertex AI calls)",
        project=settings.project,
        opts=kept,
    )
    for role in GKE_SA_ROLES:
        gcp.projects.IAMMember(
            f"gke-sa-{role.split('/')[-1]}",
            project=settings.project,
            role=role,
            member=gke_sa.email.apply(lambda email: f"serviceAccount:{email}"),
            opts=kept,
        )
    gcp.serviceaccount.IAMMember(
        "gke-sa-workload-identity",
        service_account_id=gke_sa.name,
        role="roles/iam.workloadIdentityUser",
        member=f"serviceAccount:{settings.project}.svc.id.goog[{settings.namespace}/{VERTEX_KSA}]",
        # The identity pool <project>.svc.id.goog exists only once a cluster does.
        opts=pulumi.ResourceOptions(depends_on=[cluster], retain_on_delete=True),
    )

    # 6. The ML pipeline's deploy step (fixture-tuning@) may update the classifier's Deployment.
    # The account itself comes from experiments/classifier_tuning/cloud/setup.sh.
    gcp.projects.IAMMember(
        "pipeline-container-developer",
        project=settings.project,
        role="roles/container.developer",
        member=f"serviceAccount:{settings.tuning_sa_email}",
        opts=kept,
    )

    return Infrastructure(cluster=cluster, address=address, repository=repository, gke_sa=gke_sa)
