"""The six scheduling labels from the Data contract (README.md), with the names people see.

Used by the dashboard's labels (live_labels.py), the auto-drafter (auto_drafts.py) and thread
tracking (thread_tracking.py). The source of truth for what each label means is
docs/data/labeling_rules.md.
"""

LABELS = {
    "new_request": "New request",
    "proposed_times": "Proposed times",
    "acceptance": "Acceptance",
    "reschedule": "Reschedule",
    "assistant_handoff": "Assistant handoff",
    "none": "Not scheduling",
}
