"""The rules code is the drafter's, unchanged (like the tracker's copy), so the chat's free
times, the drafter's offered times and the tracker's booking checks always agree."""

from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
DRAFTER = HERE.parent / "drafter"


@pytest.mark.parametrize("name", ["rules.py", "tiers.py", "slots.py", "rules/default_rules.json"])
def test_the_rules_code_is_the_drafters(name):
    """Copied from src/drafter unchanged; change all copies together (drafter, tracker, chat)."""
    assert (HERE / name).read_text() == (DRAFTER / name).read_text()
