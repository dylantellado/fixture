"""times.py helpers, and mentions.py staying an exact copy of the drafter's scanner."""

from pathlib import Path

from conftest import NY, dt
from times import format_interval, interval, meeting_minutes, parse_email_date

HERE = Path(__file__).resolve().parent


def test_email_dates():
    assert parse_email_date("Mon, 09 Nov 2026 08:41:00 -0500").isoformat() == "2026-11-09T08:41:00-05:00"
    assert parse_email_date("2026-11-09T08:41:00-05:00").utcoffset().total_seconds() == -5 * 3600
    for unreadable in ["", "yesterday", "Mon, 09 Nov 2026 08:41:00 -0000", "2026-11-09T08:41:00"]:
        assert parse_email_date(unreadable) is None


def test_meeting_length_and_formatting():
    assert meeting_minutes(["Could we find 45 minutes?"], 30) == (45, "email")
    assert meeting_minutes(["Quick call?"], 30) == (30, "default")
    assert format_interval(interval(dt("2026-11-13T14:00:00-05:00"), dt("2026-11-13T14:30:00-05:00")), NY) == \
        "Fri, Nov 13, 2:00–2:30 PM EST"


def test_mentions_is_the_drafters_scanner():
    """Copied from src/drafter/mentions.py with one import changed; change both together."""
    drafter = (HERE.parent / "drafter" / "mentions.py").read_text()
    ours = (HERE / "mentions.py").read_text()
    assert ours == drafter.replace("from slots import Interval\n", "from times import Interval\n")
