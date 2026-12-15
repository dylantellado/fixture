# Milestone 5 evidence

Proof that Fixture runs on GKE, scales, deploys from CI and only ships a classifier that passes the
gate. **Status (2026-12-13):** the app is live at https://34-107-217-80.sslip.io (first deployed
2026-12-12, certificate Active 26 minutes later); the smoke test, the scaling demo, the certificate
and the QR code are captured. Still to capture: the console screenshots and a gate run. Order of
the steps: [`docs/deployment.md`](../../deployment.md#first-deployment-in-order).

| | File | What it shows | How to make it |
|---|---|---|---|
| ☑ | `smoke_test.log` | The public app over HTTPS: `/health`, the About page with the api and database up, the chat page and one demo-mode answer, and the http→https redirect | `deploy/smoke_test.sh https://<host>` |
| ☑ | `scaling_demo.log` | Manual scaling up and down (`kubectl scale` tracker and drafter to 3 and back to 1, pods before, during and after) and the autoscalers on api and chat | `deploy/scaling_demo.sh` |
| ☐ | `gke_workloads.png` | GKE → Workloads, namespace `fixture`: the seven Deployments green and the `rag-index` Job completed | Cloud console screenshot |
| ☑ | `ingress_certificate.log` | The certificate `Active` for the sslip.io host (expires 2027-03-12; Google renews it), the Ingress on the static IP, and an HTTPS request with a verified certificate | `kubectl -n fixture describe managedcertificate fixture-cert` (or a Network services → Load balancing screenshot) |
| ☐ | `live_demo_chat.png` | The deployed chat in demo mode: a question about `user_01`, the answer with **✓ Checked** and its sources, the live URL in the address bar | Browser screenshot |
| ☐ | `github_actions_deploy.png` | A push to `main` with all five jobs green (`lint`, `unit-tests`, `system-test`, `manifests`, `deploy`) | GitHub → Actions screenshot |
| ☐ | `vertex_pipeline_gate.png` | The Vertex AI pipeline run: `assemble` → `ingest` → `preprocess` → `evaluate` → `validate` → `deploy-classifier`, all green | Vertex AI → Pipelines screenshot |
| ☐ | `validation.json` | The gate's own record for that run: every metric, its threshold and PASS or FAIL | `gcloud storage cp gs://<bucket>/<run_dir>/eval/validation.json docs/evidence/ms5/` (the run's folder is in its log; see [`ml_workflow.md`](../../ml_workflow.md#where-to-see-a-run)) |
| ☑ | `qr.png` | (Lives in [`docs/ms5/`](../../ms5/), not here.) The QR code for the live URL on the poster | `uv run deploy/make_qr.py https://<host>` |

Optional, if there's time: a run where the gate **blocks** a classifier. Use
`src/pipeline/run_pipeline.sh --direct --no-deploy --harness harnesses/simple_v1.yaml --notes "gate
demo"` (the prompt without the labeling rules; `--no-deploy` so nothing is rolled out even if it
passes) and screenshot the red `validate` step as `vertex_pipeline_gate_blocked.png`. We haven't
scored `simple_v1` on the held-out users' labels, so it may pass. If it does, the evidence still
shows that false alarms aren't gated (see [`ml_workflow.md`](../../ml_workflow.md#metrics-and-thresholds)).

Before committing a screenshot, check it for anything private: no real inbox rows, calendars or
email addresses other than the demo mailboxes.
