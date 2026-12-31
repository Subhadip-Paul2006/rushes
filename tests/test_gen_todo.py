"""scripts/gen_todo.py: ordering, markers and summaries of the generated to-do list (no network)."""

import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import pytest

from .clock import sleep_here

_spec = importlib.util.spec_from_file_location("gen_todo", Path(__file__).resolve().parent.parent / "scripts" / "gen_todo.py")
gen_todo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen_todo)


@pytest.fixture(autouse=True)
def explicit_repo(monkeypatch):
    # argparse evaluates the default eagerly even when a test supplies --repo.
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")


def item(n, title, pri=None, ms=None, labels=(), body="", pr=False):
    names = list(labels) + ([f"priority: {pri}"] if pri else [])
    d = {"number": n, "title": title, "labels": [{"name": x} for x in names], "body": body}
    d["milestone"] = {"title": ms} if ms else None
    if pr:
        d["pull_request"] = {}
    return d


def test_order_is_priority_then_milestone_then_number():
    items = [
        item(5, "late", "P1", "0.4: Steer"),
        item(9, "first", "P1", "0.3: Finish"),
        item(2, "p0", "P0", "1.0: Launch"),
        item(7, "same", "P1", "0.3: Finish"),
        item(1, "none", "P1"),
        item(3, "unlabelled"),
    ]
    assert [i["number"] for i in sorted(items, key=gen_todo.sort_key)] == [2, 7, 9, 5, 1, 3]


def test_render_marks_in_progress_and_summarises():
    body = "**What users see.** Renders hang on macOS. More detail follows.\n\n- [ ] later"
    text = gen_todo.render(
        [
            item(11, "Hang", "P1", "0.3: Finish", ["bug", "status: in progress", "size: S"], body),
            item(12, "Docs", "P3", None),
            item(40, "A PR", pr=True),
        ],
        "o/r",
    )
    assert text.index("## P1") < text.index("#11") < text.index("## P3")
    assert "in progress, do not start" in text
    assert "size S" in text and "bug" in text
    assert "Renders hang on macOS." in text and "More detail" not in text
    assert "/pulls)" in text and "pull/40" not in text  # a live link: a snapshot goes stale within hours
    live = gen_todo.render([item(40, "A PR", pr=True)], "o/r", live=True)
    assert "pull/40) A PR" in live and "/pulls)" not in live  # printed now, so the list is current
    assert "_Nothing open._" in text  # P0 and P2 are empty


def test_summary_is_truncated():
    s = gen_todo.summary(item(1, "t", body="word " * 100))
    assert len(s) <= gen_todo.SUMMARY_MAX and s.endswith("…")


def test_a_busy_github_is_asked_again_but_a_write_is_not_repeated(monkeypatch):
    calls, waits = [], []

    def answer(req, timeout):
        calls.append(req.method)
        if len(calls) < 3:
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, None)
        return io.BytesIO(b"[1]")

    monkeypatch.setattr(gen_todo.urllib.request, "urlopen", answer)
    sleep_here(monkeypatch, waits.append)
    assert gen_todo.api("/x", None) == [1]
    assert (len(calls), waits) == (3, [2, 5])
    calls.clear()
    with pytest.raises(urllib.error.HTTPError):
        gen_todo.api("/x", None, method="PATCH", body={})
    assert calls == ["PATCH"]


def test_update_issue_skips_disabled_repo_before_generated_output(monkeypatch, tmp_path, capsys):
    out = tmp_path / "TODO.md"
    out.write_text("keep the upstream snapshot\n")
    calls = []

    def answer(req, timeout):
        calls.append((req.method, req.full_url))
        if req.full_url.endswith("/repos/o/r") and req.method == "GET":
            return io.BytesIO(b'{"has_issues": false}')
        if req.method == "GET":
            return io.BytesIO(b"[]")
        raise urllib.error.HTTPError(req.full_url, 410, "Gone", {}, None)

    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    monkeypatch.setattr(gen_todo.urllib.request, "urlopen", answer)
    output = tmp_path / "github-output"
    assert gen_todo.main(["--repo", "o/r", "--out", str(out), "--update-issue", "--github-output", str(output)]) == 0
    assert out.read_text() == "keep the upstream snapshot\n"
    assert output.read_text() == "refreshed=false\n"
    assert calls == [("GET", "https://api.github.com/repos/o/r")]
    assert "disabled" in capsys.readouterr().err


@pytest.mark.parametrize("tracking", [None, 42])
def test_update_issue_enabled_repo_preserves_create_and_update(monkeypatch, tmp_path, tracking):
    out = tmp_path / "TODO.md"
    calls = []
    existing = [item(7, "test", "P1", "0.3: Finish")]
    if tracking is not None:
        existing.append(item(tracking, gen_todo.ISSUE_TITLE))

    def answer(req, timeout):
        calls.append((req.method, req.full_url, req.data))
        if req.full_url.endswith("/repos/o/r") and req.method == "GET":
            return io.BytesIO(b'{"has_issues": true}')
        if req.method == "GET":
            return io.BytesIO(json.dumps(existing).encode())
        return io.BytesIO(b'{"number": 42}')

    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    monkeypatch.setattr(gen_todo.urllib.request, "urlopen", answer)
    output = tmp_path / "github-output"
    assert gen_todo.main(["--repo", "o/r", "--out", str(out), "--update-issue", "--github-output", str(output)]) == 0
    assert output.read_text() == "refreshed=true\n"
    assert "#7" in out.read_text()
    assert gen_todo.ISSUE_TITLE not in json.loads(calls[-1][2])["body"].split("## P0")[1]
    assert calls[0][:2] == ("GET", "https://api.github.com/repos/o/r")
    assert [method for method, _, _ in calls] == ["GET", "GET", "GET", "POST" if tracking is None else "PATCH"]
    assert calls[-1][1].endswith("/issues" if tracking is None else f"/issues/{tracking}")


@pytest.mark.parametrize("status", [403, 410, 422])
def test_update_issue_unexpected_write_errors_are_not_swallowed(monkeypatch, tmp_path, status):
    calls = []

    def answer(req, timeout):
        calls.append(req.method)
        if req.full_url.endswith("/repos/o/r") and req.method == "GET":
            return io.BytesIO(b'{"has_issues": true}')
        if req.method == "GET":
            return io.BytesIO(b"[]")
        raise urllib.error.HTTPError(req.full_url, status, "unexpected", {}, None)

    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    monkeypatch.setattr(gen_todo.urllib.request, "urlopen", answer)
    output = tmp_path / "github-output"
    with pytest.raises(urllib.error.HTTPError) as exc:
        gen_todo.main(["--repo", "o/r", "--out", str(tmp_path / "TODO.md"), "--update-issue", "--github-output", str(output)])
    assert not output.exists()
    assert exc.value.code == status
    assert calls == ["GET", "GET", "GET", "POST"]


def test_without_update_issue_does_not_query_repository_metadata(monkeypatch, capsys):
    calls = []

    def answer(req, timeout):
        calls.append((req.method, req.full_url))
        return io.BytesIO(b"[]")

    monkeypatch.setattr(gen_todo.urllib.request, "urlopen", answer)
    assert gen_todo.main(["--repo", "o/r", "--stdout"]) == 0
    assert "# To do" in capsys.readouterr().out
    assert calls == [("GET", "https://api.github.com/repos/o/r/issues?state=open&per_page=100&page=1")]


@pytest.mark.parametrize("response", [b"{}", b'{"has_issues": null}', b'{"has_issues": "false"}'])
def test_update_issue_missing_or_invalid_metadata_is_failure(monkeypatch, tmp_path, capsys, response):
    calls = []

    def answer(req, timeout):
        calls.append((req.method, req.full_url))
        return io.BytesIO(response)

    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    monkeypatch.setattr(gen_todo.urllib.request, "urlopen", answer)
    out = tmp_path / "TODO.md"
    assert gen_todo.main(["--repo", "o/r", "--out", str(out), "--update-issue"]) == 1
    assert not out.exists()
    assert "has_issues" in capsys.readouterr().err
    assert calls == [("GET", "https://api.github.com/repos/o/r")]


def test_update_issue_metadata_failure_is_reported_without_writing(monkeypatch, tmp_path, capsys):
    calls = []

    def answer(req, timeout):
        calls.append((req.method, req.full_url))
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setenv("GITHUB_TOKEN", "dummy")
    monkeypatch.setattr(gen_todo.urllib.request, "urlopen", answer)
    out = tmp_path / "TODO.md"
    assert gen_todo.main(["--repo", "o/r", "--out", str(out), "--update-issue"]) == 1
    assert not out.exists()
    assert "403" in capsys.readouterr().err
    assert calls == [("GET", "https://api.github.com/repos/o/r")]


def test_update_issue_requires_token_before_reading_repository(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected API request")

    monkeypatch.setattr(gen_todo.urllib.request, "urlopen", unexpected)
    out = tmp_path / "TODO.md"
    assert gen_todo.main(["--repo", "o/r", "--out", str(out), "--update-issue"]) == 1
    assert not out.exists()
    assert "GITHUB_TOKEN" in capsys.readouterr().err


def test_workflow_only_refreshes_downstream_after_success():
    import yaml

    workflow = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "todo.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["todo"]["steps"]
    refresh = next(step for step in steps if step.get("id") == "refresh")
    assert '--update-issue --github-output "$GITHUB_OUTPUT"' in refresh["run"]
    downstream = steps[steps.index(refresh) + 1 :]
    assert len(downstream) == 3
    assert all(step["if"] == "steps.refresh.outputs.refreshed == 'true'" for step in downstream)
