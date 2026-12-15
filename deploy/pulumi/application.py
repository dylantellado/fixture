"""The app on the cluster: the namespace, then every deploy/k8s/ manifest (deploy.sh's step 6).

Deployments, Services, HPAs, disks (PersistentVolumeClaims), the ConfigMap, the service accounts
and the HTTPS Ingress with its managed certificate, all from the committed YAML.
"""

import pulumi
import pulumi_kubernetes as k8s

import manifests
from infrastructure import Infrastructure
from settings import Settings


def kubeconfig(cluster) -> pulumi.Output[str]:
    """A kubeconfig for the new cluster that signs in through gke-gcloud-auth-plugin (the same as
    `gcloud container clusters get-credentials`): no token is stored in the Pulumi state."""
    return pulumi.Output.all(cluster.name, cluster.endpoint, cluster.master_auth.cluster_ca_certificate).apply(
        lambda args: f"""apiVersion: v1
kind: Config
clusters:
- name: {args[0]}
  cluster:
    server: https://{args[1]}
    certificate-authority-data: {args[2]}
contexts:
- name: {args[0]}
  context:
    cluster: {args[0]}
    user: {args[0]}
current-context: {args[0]}
users:
- name: {args[0]}
  user:
    exec:
      apiVersion: client.authentication.k8s.io/v1beta1
      command: gke-gcloud-auth-plugin
      provideClusterInfo: true
      installHint: gcloud components install gke-gcloud-auth-plugin
"""
    )


def public_host(settings: Settings, infra: Infrastructure) -> pulumi.Output[str]:
    """fixture:host if set, otherwise <static IP with dashes>.<host_suffix>, as deploy.sh does."""
    if settings.host:
        return pulumi.Output.from_input(settings.host)
    return infra.address.address.apply(lambda ip: f"{ip.replace('.', '-')}.{settings.host_suffix}")


def create(settings: Settings, infra: Infrastructure, host: pulumi.Output[str]) -> None:
    provider = k8s.Provider(
        "gke",
        kubeconfig=kubeconfig(infra.cluster),
        enable_server_side_apply=True,  # Pulumi adopts objects that kubectl created (an upsert)
        enable_config_map_mutable=True,  # change fixture-config in place instead of replacing it
    )
    on_cluster = pulumi.ResourceOptions(provider=provider)

    namespace = k8s.yaml.ConfigGroup(
        "namespace",
        files=[str(manifests.K8S_DIR / "namespace.yaml")],
        transformations=[manifests.force_apply],
        opts=on_cluster,
    )

    values = manifests.placeholder_values(
        project=settings.project,
        registry=settings.registry,
        tag=settings.image_tag,
        classifier_image=settings.classifier_image,
        gke_sa=settings.gke_sa_email,
        static_ip_name=settings.static_ip_name,
    )
    k8s.yaml.ConfigGroup(
        "app",
        yaml=[manifests.render(path, values) for path in manifests.app_files()],
        transformations=[manifests.fill_host(host), manifests.force_apply, manifests.keep_classifier_image],
        opts=pulumi.ResourceOptions(provider=provider, depends_on=[namespace]),
    )
