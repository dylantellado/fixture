"""Fixture on GKE, provisioned with Pulumi (docs/deployment.md, "Provision with Pulumi").

  infrastructure.py  APIs, Artifact Registry, the Autopilot cluster, the static IP, Workload Identity
  application.py     the namespace and the deploy/k8s/ manifests (unless fixture:deploy_app is false)
  manifests.py       fills deploy/k8s/'s placeholders the way deploy/render_manifests.sh does
  settings.py        the stack's config (Pulumi.dev.yaml)

Kept out on purpose: the two Secrets (deploy/setup_cluster.sh), the demo index Job
(deploy/deploy.sh --index) and the GitHub Actions setup (deploy/setup_github_ci.sh).
"""

import pulumi

import application
import infrastructure
import settings as stack_settings

settings = stack_settings.load()
infra = infrastructure.create(settings)
host = application.public_host(settings, infra)
if settings.deploy_app:
    application.create(settings, infra, host)

pulumi.export("cluster", infra.cluster.name)
pulumi.export("registry", settings.registry)
pulumi.export("static_ip", infra.address.address)
pulumi.export("url", host.apply(lambda h: f"https://{h}"))
# Add this to the "Fixture Web" OAuth client's authorized redirect URIs.
pulumi.export("redirect_uri", host.apply(lambda h: f"https://{h}/auth/callback"))
