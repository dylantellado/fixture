# Milestone 5 evidence

Proof that Fixture runs on GKE, scales, deploys from CI and only ships a classifier that passes the
gate. **Status (2026-12-15):** the app is live at https://34-107-217-80.sslip.io (first deployed
2026-12-12, certificate Active 26 minutes later); the smoke test, the scaling demo, the certificate,
the live chat and the QR code are captured. Everything is captured as of Dec 15.
Order of the steps: [`docs/deployment.md`](../../deployment.md#first-deployment-in-order). The
no-sign-in demo chat was removed after the showcase (Dec 14, 2026), so the chat evidence is a
signed-in test account, not a demo mailbox.

| | File | What it shows | How to make it |
|---|---|---|---|
| ☑ | `smoke_test.log` | The public app over HTTPS: `/health`, the sign-in, About and Privacy pages, the chat sending signed-out visitors to sign in, and the http→https redirect. Re-run Dec 15 after the last merges: 6 of 6 pass | `deploy/smoke_test.sh https://<host>` |
| ☑ | `scaling_demo.log` | Manual scaling up and down (`kubectl scale` tracker and drafter to 3 and back to 1, pods before, during and after) and the autoscalers on api and chat | `deploy/scaling_demo.sh` |
| ☑ | `gke_workloads.png` | GKE → Workloads, namespace `fixture`: the seven Deployments green and the `rag-index` Job completed | Cloud console screenshot |
| ☑ | `ingress_certificate.log` | The certificate `Active` for the sslip.io host (expires 2027-03-12; Google renews it), the Ingress on the static IP, and an HTTPS request with a verified certificate | `kubectl -n fixture describe managedcertificate fixture-cert` (or a Network services → Load balancing screenshot) |
| ☑ | `live_chat.png` | The deployed chat on the live URL, signed in as our test account (Dec 14): "When am I free for 30 minutes this week?" answered from its calendar, with **✓ Checked** and its 7 sources | Browser screenshot |
| ☑ | `github_actions_deploy.png` | A push to `main` (the merge of #43, Dec 15) with every job green: `lint`, the 14 `unit-tests`, `system-test`, `manifests` and `deploy` | GitHub → Actions screenshot |
| ☑ | `vertex_pipeline_gate.png` | The Vertex AI pipeline run `fixture-data-eval-deploy-20261215154733` (Dec 15): `assemble` → `ingest` → `preprocess` → `evaluate` → `validate` → `deploy-classifier`, 7/7 steps green. The classifier on GKE now carries the annotation `fixture/validated-by` with this run's name. Two earlier runs that day passed the gate but failed in `deploy-classifier` (fixed in #44); one stopped at `evaluate` when 5 Gemini calls failed, as designed | Vertex AI → Pipelines screenshot |
| ☑ | `validation.json` | The gate's own record for that run: 150 of 150 scored, scheduling recall 1.0, hard negatives 1.0, label macro F1 1.0, `needs_response` recall 0.961; every check PASS | `gcloud storage cp gs://<bucket>/<run_dir>/eval/validation.json docs/evidence/ms5/` (the run's folder is in its log; see [`ml_workflow.md`](../../ml_workflow.md#where-to-see-a-run)) |
| ☑ | `load_test.log` | The api's autoscaler under load: a temporary pod sends parallel requests to `/health`, the autoscaler adds pods (1 → 3), and after the load stops it scales back down to 1 | `deploy/load_test.sh` |
| ☑ | `pulumi_import.log` | Pulumi adopting the 13 existing Google Cloud resources (APIs, registry, cluster, static IP, service account and its roles) into its state, changing nothing | `pulumi import --file import.json` (in `deploy/pulumi`) |
| ☑ | `pulumi_preview.log` | `pulumi preview --diff` against the real project: the 13 resources unchanged, no replacement, the Kubernetes objects adopted in place | `pulumi preview --diff` ([guide](../../deployment.md#provision-with-pulumi)) |
| ☑ | `qr.png` | (Lives in [`docs/ms5/`](../../ms5/), not here.) The QR code for the live URL on the poster | `uv run deploy/make_qr.py https://<host>` |

Optional, if there's time: a run where the gate **blocks** a classifier. Use
`src/pipeline/run_pipeline.sh --direct --no-deploy --harness harnesses/simple_v1.yaml --notes "gate
demo"` (the prompt without the labeling rules; `--no-deploy` so nothing is rolled out even if it
passes) and screenshot the red `validate` step as `vertex_pipeline_gate_blocked.png`. We haven't
scored `simple_v1` on the held-out users' labels, so it may pass. If it does, the evidence still
shows that false alarms aren't gated (see [`ml_workflow.md`](../../ml_workflow.md#metrics-and-thresholds)).

Before committing a screenshot, check it for anything private: only the test account's own
emails and calendar, never anyone's real inbox.
