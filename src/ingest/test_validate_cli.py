"""Tests for validate.py's command line: exit codes, reported problems and the summary.

The fake-corpus rules themselves (generated_corpus_errors) are tested in test_validation.py.
"""

import json
import runpy
import sys

import pytest

import validate

USERS = [
    {"user_id": "user_01", "name": "Priya Shah", "email": "priya.shah@example.com"},
    {"user_id": "user_02", "name": "Marcus Bell", "email": "marcus.bell@example.com"},
]


def make_thread(user_id="user_01", thread_id="t001", body="Could we meet Tuesday?"):
    """A small thread that passes the contract and the fake-corpus rules."""
    return {
        "user_id": user_id,
        "thread_id": thread_id,
        "subject": "Coffee chat",
        "participants": ["Dana Whitfield <dana.whitfield@careers.college.example>", "Student <student@example.com>"],
        "messages": [
            {
                "sender": "Student <student@example.com>",
                "recipients": ["Dana Whitfield <dana.whitfield@careers.college.example>"],
                "timestamp": "Thu, 03 Sep 2026 10:02:00 -0400",
                "body": body,
                "label": "new_request",
            },
            {
                "sender": "Dana Whitfield <dana.whitfield@careers.college.example>",
                "recipients": ["Student <student@example.com>"],
                "timestamp": "Thu, 03 Sep 2026 14:30:00 -0400",
                "body": "Tue Sep 8 at 3:00 works.",
                "label": "acceptance",
            },
        ],
    }


def write_jsonl(path, lines):
    """Write one line per item: dicts as JSON, strings as they are."""
    path.write_text("".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines))
    return path


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    """Returns a function that runs validate.py with these arguments and returns (exit code, output)."""
    users = tmp_path / "users.json"
    users.write_text(json.dumps(USERS))

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["validate.py", *map(str, args), "--users", str(users)])
        code = validate.main()
        return code, capsys.readouterr().out

    return run


def test_valid_file_passes_with_a_summary(cli, tmp_path):
    # Exit 0, no ERROR lines, and a count of threads, messages and labels.
    threads = write_jsonl(tmp_path / "threads.jsonl", [make_thread("user_01"), make_thread("user_02")])
    code, out = cli(threads)
    assert code == 0
    assert "ERROR" not in out and "WARNING" not in out
    assert "2 valid threads, 4 messages" in out
    assert "  new_request        2\n" in out
    assert "  acceptance         2\n" in out
    assert out.endswith("0 errors, 0 warnings\n")


def test_blank_lines_are_skipped(cli, tmp_path):
    # Empty lines in a JSONL file are not threads and not errors.
    threads = write_jsonl(tmp_path / "threads.jsonl", ["", make_thread(), "   "])
    code, out = cli(threads)
    assert code == 0
    assert "1 valid threads, 2 messages" in out


def test_invalid_json_is_reported_with_file_and_line(cli, tmp_path):
    # A broken line is an error naming the file and line, and the other lines are still checked.
    threads = write_jsonl(tmp_path / "threads.jsonl", [make_thread(), "{not json"])
    code, out = cli(threads)
    assert code == 1
    assert "ERROR   threads.jsonl line 2: invalid JSON" in out
    assert "1 valid threads, 2 messages" in out
    assert "1 errors, 0 warnings" in out


def test_contract_errors_are_reported_with_the_file_name(cli, tmp_path):
    # validation.py's problems are printed and the bad thread isn't counted as valid.
    threads = write_jsonl(tmp_path / "threads.jsonl", [make_thread(user_id="user_99")])
    code, out = cli(threads)
    assert code == 1
    assert "ERROR   threads.jsonl: user_99/t001: unknown user_id (not in users.json)" in out
    assert "0 valid threads, 0 messages" in out


def test_same_thread_twice_is_an_error_even_across_files(cli, tmp_path):
    # One user can't have two threads with the same id, wherever they come from.
    first = write_jsonl(tmp_path / "a.jsonl", [make_thread()])
    second = write_jsonl(tmp_path / "b.jsonl", [make_thread()])
    code, out = cli(first, second)
    assert code == 1
    assert "ERROR   user_01/t001: appears 2 times" in out
    assert "2 valid threads, 4 messages" in out


def test_same_thread_id_in_two_inboxes_is_not_a_duplicate(cli, tmp_path):
    # thread_id is unique within a user, so user_01/t001 and user_02/t001 are different threads.
    threads = write_jsonl(tmp_path / "threads.jsonl", [make_thread("user_01"), make_thread("user_02")])
    code, out = cli(threads)
    assert code == 0
    assert "appears" not in out


def test_corpus_rules_run_only_with_the_generated_flag(cli, tmp_path):
    # A thread id like "intro-1" meets the contract but not the fake-corpus plan.
    threads = write_jsonl(tmp_path / "threads.jsonl", [make_thread(thread_id="intro-1")])
    code, out = cli(threads)
    assert code == 0
    code, out = cli(threads, "--generated")
    assert code == 1
    assert "ERROR   threads.jsonl: user_01/intro-1: thread_id should look like t001" in out


def test_corpus_warnings_are_printed_but_do_not_fail(cli, tmp_path):
    # A real-looking phone number is only a warning, so the run still exits 0.
    threads = write_jsonl(tmp_path / "threads.jsonl", [make_thread(body="Call me at (617) 495-1000.")])
    code, out = cli(threads, "--generated")
    assert code == 0
    [warning] = [line for line in out.splitlines() if line.startswith("WARNING")]
    assert warning.startswith("WARNING threads.jsonl: user_01/t001 msg 0: ")
    assert "495-1000' looks like a non-fictional phone number" in warning
    assert "0 errors, 1 warnings" in out


def test_users_file_is_required(tmp_path, monkeypatch):
    # Without --users there is nothing to check user_ids against, so argparse stops with a usage error.
    threads = write_jsonl(tmp_path / "threads.jsonl", [make_thread()])
    monkeypatch.setattr(sys, "argv", ["validate.py", str(threads)])
    with pytest.raises(SystemExit) as stop:
        validate.main()
    assert stop.value.code == 2


@pytest.mark.parametrize("thread_id, expected_code", [("t001", 0), ("", 1)])
def test_script_exit_code_matches_the_result(tmp_path, monkeypatch, capsys, thread_id, expected_code):
    # Run as a script (python validate.py ...), the exit code is what shells and CI see.
    users = tmp_path / "users.json"
    users.write_text(json.dumps(USERS))
    threads = write_jsonl(tmp_path / "threads.jsonl", [make_thread(thread_id=thread_id)])
    monkeypatch.setattr(sys, "argv", ["validate.py", str(threads), "--users", str(users)])
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(validate.__file__, run_name="__main__")
    assert stop.value.code == expected_code
