"""Hermetic Auto fixtures in the same format as mandrel-coord auto report v1."""

from __future__ import annotations

import hashlib
import json
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orch_hub import api
from orch_hub.auto_window import instant
from orch_hub.config import Config
from orch_hub.models import ManagedRepo

TASK = "2026-01-01-catalog-sync"
RID = "20260101T220000Z-sample-" + TASK
FIRST = "a" * 32
SECOND = "b" * 32
START = "2026-01-01T21:59:59.900000Z"
ASK = "2026-01-01T23:30:00Z"
OFF = "2026-01-02T00:00:00.123456Z"
ANSWER = "2026-01-02T00:01:00Z"
END = "2026-01-02T00:02:00Z"
PATH = "/api/repos/sample/auto-report"
TOKEN = "isolated-test"
MESSAGE = "Which catalog should be authoritative?\n" + "原始问题 · " * 500
REPLY = "Use the local catalog.\nKeep <script>example()</script> as text."


def put(file: Path, data) -> None:
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def repo(path: Path) -> ManagedRepo:
    return ManagedRepo(path.name, path, path / "manifest")


def event(at, kind, client="codex", **kwargs):
    return dict(at=at, kind=kind, client=client, driver="test-driver", **kwargs)


def cycle(key=FIRST, start=START, end=OFF, **kwargs) -> dict:
    events = [event(start, "on", "claude")]
    if end:
        events.append(event(end, "off", reason="usage-cap"))
    record = dict(version=1, auto_run_id=key, started_at=start, ended_at=end,
                  phase="ended" if end else "active", end_reason="usage-cap" if end else None,
                  partial=False, policy={"client": "codex", "codex-cap": "40", "private": "secret!"},
                  usage=[dict(name="codex", used="40", cap="40", at=end or start)],
                  run_ids=[RID], pending=[], events=events, journal_start=0, journal_end=None)
    return {**record, **kwargs}


def sample(home: Path) -> tuple[Path, Path]:
    root = home / "sample"
    c = root / ".coord"
    run = home / "hub" / "runs" / RID
    put(c / "project.json", dict(lanes=[1], mode="maintenance"))
    put(c / "auto-last", "client: claude\nall-cap: 80\nprivate: secret!\n")
    put(c / "auto-usage", f"all\t72\t{END}\n")
    put(c / "auto-log.md", f"""### {ASK} | lane 1 | {TASK} | start | auto
Run {RID}.
### {OFF} | lane - | - | usage-cap | auto
Reached the cap.
### {ANSWER} | lane 1 | {TASK} | answer | planning
question: run {RID} seq 1 kind blocked
answer (as sent):
{REPLY}
basis (local):
Catalog version matches the deployment manifest.
""")
    put(run / "run.json", dict(run_id=RID, task_id=TASK, repo_path=str(root),
                               started_ts="2026-01-01T22:00:00Z", ended_ts=END, exit_code=0))
    put(run / "sessions.json", dict(sessions=[dict(role="dev"), dict(role="review")]))
    put(run / "control/001-question.json", dict(seq=1, kind="blocked", message=MESSAGE, ts=ASK))
    put(run / "control/001-answer.json", dict(seq=1, ts=ANSWER, responder="orch-hub", answer=REPLY))
    put(root / ".ai-tasks/archive" / (TASK + ".md"), """---
status: completed
session-est: 2/3
---
# Catalog synchronization
## Goal
Keep the local catalog in sync.
## Split
- Phase: ready
- Target: 2026-01-02-catalog-verification
- Transferred: Verify the migration.
## Session log
### Work
- Verdict: changes-requested
### Done
- Kind: split
""")
    return root, run


@pytest.fixture
def hub(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    root, run = sample(home)
    repos = [repo(root)]
    monkeypatch.setattr(api, "discover_repos", lambda _: repos)
    config = Config(mandrel_path=home / "unused", data_dir=home / "hub", token=TOKEN)
    client = TestClient(api.create_app(config), headers={"Authorization": "Bearer " + TOKEN})
    return client, root, run, repos


def read(client, **params):
    response = client.get(PATH, params=params)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def cursor(root):
    key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
    return root.parent / ".mandrel-coord/reviews" / (key + ".json")


def test_legacy_cross_midnight_and_full_evidence(hub):
    client, root, run, _ = hub
    before = {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()}
    data = read(client)
    assert data["window"] == "available" and data["auto"] is False
    assert not data["since"] and not data["until"]
    assert data["stop"]["reason"] == "usage-cap"
    assert data["policy"] == {"client": "claude", "all-cap": "80"}
    assert data["usage"][0]["used"] == 72
    assert data["usage_at_stop"] == []
    assert data["summary"] == dict(runs=1, tasks=1, ended=1, completed=0, split=1, failed=0,
                                   dev=1, review=1, changes=1, questions=1, planning=1,
                                   owner=0, pending=0, open_runs=0, outstanding=0, unverified=0)
    t, q = data["tasks"][0], data["questions"][0]
    assert t["open_at_stop"] and t["result"] == "split" and t["at_end"] == "ended"
    assert "Verify the migration." in t["transfer"] and t["split"].endswith("verification")
    assert q["open_at_stop"] and not q["open_at_end"] and q["who"] == "planning"
    assert q["question"] == MESSAGE and q["answer"] == REPLY
    assert q["basis"].startswith("Catalog version") and q["wait_seconds"] == 1860
    assert q["wait_at_stop"] == 1800
    assert before == {p: p.read_bytes() for p in root.parent.rglob("*") if p.is_file()}
    put(root / ".coord/AUTO", f"since: {ANSWER}\nepoch: irrelevant\n")
    assert read(client)["window"] == "available"


def test_half_open_bounds_cross_window_context_and_source(hub):
    client, root, run, _ = hub
    put(run / "control/001-answer.json", dict(seq=1, ts=ANSWER, responder="dashboard", answer="No"))
    early = read(client, since="2026-01-02T06:00:00+08:00", until=ANSWER)
    assert early["summary"]["runs"] == early["summary"]["questions"] == 1
    assert early["summary"]["owner"] == early["summary"]["ended"] == 0
    assert early["summary"]["pending"] == early["summary"]["outstanding"] == 1
    assert early["tasks"][0]["at_end"] == "waiting"
    assert early["questions"][0]["answer"] == "No"
    late = read(client, since=ANSWER, until="2026-01-03")
    assert late["summary"]["runs"] == late["summary"]["questions"] == 0
    assert late["summary"]["owner"] == late["summary"]["ended"] == 1
    assert late["questions"][0]["issues"] and late["questions"][0]["question"] == MESSAGE
    assert [e["event"] for e in late["events"]] == ["answer"]
    assert read(client, since=END)["summary"]["ended"] == 1
    assert not read(client, since="2026-01-02T00:02:00.000001Z")["tasks"]


def test_cycle_membership_offsets_and_terminal_event(hub):
    client, root, run, _ = hub
    c = root / ".coord"
    prefix = f"### {ASK} | lane - | - | earlier | planning\n你好\n"
    inside = "### 2026-01-02T00:00:00Z | lane - | - | rotation | planning\n交接\n"
    after = inside.replace("rotation", "next")
    put(c / "auto-log.md", prefix + inside + after)
    record = cycle(journal_start=len(prefix.encode()), journal_end=len((prefix + inside).encode()),
                   pending=[dict(run_id=RID, seq=1, kind="blocked", task=TASK)])
    put(c / "auto-runs" / (FIRST + ".json"), record)
    old = read(client)
    assert old["window"] == "closed" and old["auto_run_id"] == FIRST
    assert old["usage"][0]["used"] == 40 and old["snapshot"]["usage"][0]["used"] == 72
    assert old["pending_at_stop"] == record["pending"] and "secret!" not in json.dumps(old)
    assert [e["event"] for e in old["events"]] == ["on", "rotation", "off"]
    assert old["questions"][0]["open_at_stop"] and old["tasks"][0]["open_at_stop"]
    assert not any(e["event"] == "off" for e in read(client, until=OFF)["events"])
    assert read(client, since=OFF)["events"][0]["event"] == "off"
    put(c / "AUTO", f"auto_run_id: {SECOND}\nepoch: new\nsince: {END}\n")
    put(c / "auto-runs" / (SECOND + ".json"), cycle(
        SECOND, OFF, None, phase="paused", run_ids=[], journal_start=len((prefix + inside).encode()),
        events=[event(OFF, "on", "claude"), event(ANSWER, "release", "claude"),
                event(ANSWER, "takeover"), event(ANSWER, "resume"), event(END, "pause")]))
    active = read(client)
    assert active["auto_run_id"] == SECOND and active["phase"] == "paused"
    assert instant(active["since"]) == instant(OFF) and not active["tasks"]
    assert len(active["auto_runs"]) == 2 and len(active["events"]) == 6
    assert read(client, window=FIRST)["auto_run_id"] == FIRST
    assert client.get(PATH, params={"window": "c" * 32}).status_code == 404


def test_incremental_cursor_is_explicit_monotonic_and_bound_to_snapshot(hub):
    client, root, run, repos = hub
    dest = cursor(root)
    first = read(client, window="since-review")
    assert first["summary"]["questions"] == 1 and first["review"]["first_review"]
    assert first["review"]["snapshot_at"] == first["generated"]
    assert "receipt" not in read(client) and not dest.parent.exists()
    progress = PATH + "/review"
    receipt = {"receipt": first["receipt"]}
    assert client.post(progress, json={"receipt": "2030-01-01"}).status_code == 409
    assert client.post(progress, json={**receipt, "path": str(root)}).status_code == 422
    other = root.parent / "other"
    other.mkdir()
    repos.append(repo(other))
    assert client.post("/api/repos/other/auto-report/review", json=receipt).status_code == 409
    assert not dest.parent.exists()
    # Arrives while the reader is looking at the page. The click may only
    # acknowledge the original snapshot, so this belongs to the next read.
    now = datetime.now(timezone.utc).isoformat()
    with (root / ".coord/auto-log.md").open("a") as f:
        f.write(f"### {now} | lane - | - | wake | auto\nLater event\n")
    assert client.post(progress, json=receipt).json()["reviewed_through"] == first["generated"]
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600 and dest.with_suffix(".lock").is_file()
    stored = json.loads(dest.read_text())
    assert stored["version"] == 1 and instant(stored["reviewed_through"]) == instant(first["generated"])
    nxt = read(client, window="since-review")
    assert [e["event"] for e in nxt["events"]] == ["wake"]
    assert nxt["questions"] == nxt["tasks"] == []
    assert read(client, window="since-review")["events"] == nxt["events"]
    assert client.post(progress, json={"receipt": nxt["receipt"]}).status_code == 200
    assert client.post(progress, json=receipt).json()["reviewed_through"] == nxt["generated"]
    assert read(client, window="since-review")["events"] == []
    repos.clear()
    assert client.post(progress, json=receipt).status_code == 404


def test_coord_cursor_keeps_new_replies_and_finishes_across_cycles(hub):
    client, root, run, _ = hub
    put(cursor(root), dict(version=1, reviewed_through=OFF))
    put(root / ".coord/auto-runs" / (FIRST + ".json"), cycle())
    put(root / ".coord/auto-runs" / (SECOND + ".json"), cycle(SECOND, ANSWER, END))
    result = read(client, window="since-review")
    assert result["summary"]["questions"] == result["summary"]["runs"] == 0
    assert result["summary"]["planning"] == result["summary"]["ended"] == 1
    assert result["questions"][0]["answered_here"] and not result["tasks"][0]["started_here"]
    assert {e.get("auto_run_id") for e in result["events"]} >= {FIRST, SECOND}
    assert instant(json.loads(cursor(root).read_text())["reviewed_through"]) == instant(OFF)


def test_auth_filters_and_membership(hub):
    client, root, run, repos = hub
    for url in ("/api/auto/projects", PATH, PATH + "/review"):
        response = client.request("POST" if url.endswith("review") else "GET", url,
                                  headers={"Authorization": "Bearer invalid"})
        assert response.status_code == 401
    assert client.get("/api/repos/unknown/auto-report").status_code == 404
    assert client.post(PATH).status_code == 405
    for params in ({"runs": "/tmp"}, {"cmd": "auto on"}, {"window": "../test"},
                   {"since": "2026-02-30"}, {"since": END, "until": START},
                   {"window": "range"}, {"window": "history", "until": END},
                   [("since", START), ("since", END)]):
        assert client.get(PATH, params=params).status_code == 400
    assert client.get("/api/auto/projects").json() == {"projects": [
        dict(name="sample", configured=True, enabled=False)]}
    repos.clear()
    assert client.get(PATH).status_code == 404


def test_unregistered_lane_and_unrelated_run_are_excluded(hub):
    client, root, run, repos = hub
    sibling = root.with_name("sample-lane2")
    put(root / ".coord/project.json", dict(lanes=[1, 2, 9, "../other"]))
    put(run / "run.json", dict(run_id=RID, task_id=TASK, repo_path=str(sibling), started_ts=START))
    put(sibling / ".ai-tasks" / (TASK + ".md"), "# Lane-only evidence")
    assert not read(client)["questions"] and "Lane-only" not in client.get(PATH).text
    repos.append(repo(sibling))
    assert read(client)["tasks"][0]["title"] == "Lane-only evidence"
    put(run / "run.json", dict(run_id="wrong", task_id=TASK, repo_path=str(root), started_ts=START))
    assert read(client)["tasks"] == []
    put(run / "run.json", dict(run_id=RID, task_id="../private", repo_path=str(root), started_ts=START))
    assert read(client)["tasks"] == []


def test_links_malformed_records_and_missing_receipts(hub):
    client, root, run, _ = hub
    data = json.loads((run / "run.json").read_text())
    put(run / "run.json", {**data, "ended_ts": None})
    (run / "control/001-answer.json").unlink()
    first = read(client)
    assert first["summary"]["planning"] == 0 and first["summary"]["pending"] == 1
    assert first["questions"][0]["journal_answer"] == REPLY
    put(run / "control/001-answer.json", dict(seq=2, ts=ANSWER, answer=REPLY))
    assert read(client)["questions"][0]["who"] == "incomplete"
    put(run / "control/001-answer.json", dict(seq=1, ts=ANSWER, answer="unverified"))
    assert read(client)["questions"][0]["who"] == "unknown"
    put(run / "control/001-answer.json", "{")
    put(run / "control/002-question.json", dict(seq=2, ts="bad"))
    put(root / ".coord/auto-runs" / (FIRST + ".json"), dict(version=1))
    put(root / ".coord/auto-pending.json", dict(events=[]))
    partial = read(client)
    assert partial["warnings"] and partial["summary"]["unverified"] == 2
    (run / "control").rename(run / "outside")
    (run / "control").symlink_to(run / "outside")
    assert not read(client)["questions"] and MESSAGE not in client.get(PATH).text
    (root / ".ai-tasks").rename(root / "outside")
    (root / ".ai-tasks").symlink_to(root / "outside")
    assert "Verify the migration" not in client.get(PATH).text
    (root / ".coord").rename(root / "coord")
    (root / ".coord").symlink_to(root / "coord")
    assert not read(client)["available"]


def test_bad_cursor_is_never_overwritten(hub):
    client, root, run, _ = hub
    dest = cursor(root)
    receipt = read(client, window="since-review")["receipt"]
    put(dest, "{")
    data = read(client, window="since-review")
    assert data["review_error"] and "receipt" not in data
    assert client.post(PATH + "/review", json=dict(receipt=receipt)).status_code == 409
    assert dest.read_text() == "{"
    dest.unlink()
    dest.symlink_to(run / "run.json")
    assert read(client)["review_error"]
    assert client.post(PATH + "/review", json=dict(receipt=receipt)).status_code == 409
    assert dest.is_symlink()


def test_live_phase_policy_blockers_and_dispatch_only_run(hub):
    client, root, run, _ = hub
    c = root / ".coord"
    (c / "auto-log.md").unlink()
    put(c / "auto-dispatch-1.json", {"run_id": RID})
    put(c / "state.md", f"- Hold 1 | {TASK}\n- Hold 2 | {TASK}")
    name = hashlib.sha256(f'["maintenance","1:{TASK}"]'.encode()).hexdigest() + ".json"
    put(c / "blockers" / name, {
        "catalog": {"cause": "pending review", "verify": "check version", "owner": "operator"},
        "resolved": {"resolution": "done"},
    })
    assert read(client)["summary"]["runs"] == 1
    put(c / "AUTO", f"auto_run_id: {FIRST}\nclient: claude\n")
    put(c / "auto-runs" / (FIRST + ".json"), cycle(
        end=None, phase="released", partial=True, events=[
            event(START, "on", "claude", policy={"risk": "on", "token": "secret!"}),
            event(ASK, "usage", usage=[dict(name="codex", cap="42", used="40", at=ASK)]),
            event(OFF, "release"),
        ]))
    r = read(client)
    assert r["active_phase"] == "released" and r["partial"] and r["window"] == "current"
    assert r["held"] == ["1:" + TASK] and len(r["dependencies"]) == 1
    assert r["dependencies"][0]["verify"] == "check version"
    assert "secret!" not in json.dumps(r)
    assert json.loads(r["events"][1]["body"])["usage"][0]["used"] == 40


def test_open_questions_not_new_again_in_incremental_report(hub):
    client, root, run, _ = hub
    put(cursor(root), dict(version=1, reviewed_through=END))
    data = json.loads((run / "run.json").read_text())
    put(run / "run.json", {**data, "ended_ts": None})
    put(run / "control/002-question.json", dict(seq=2, kind="plan-gate", ts=ASK, banner="Await approval"))
    r = read(client, window="since-review")
    assert [q["seq"] for q in r["questions"]] == [2]
    assert r["summary"]["questions"] == r["summary"]["pending"] == r["summary"]["planning"] == 0
    assert r["summary"]["outstanding"] == 1 and r["questions"][0]["who"] == "pending"


def test_cycle_with_missing_run_preserves_explicit_stop_pending(hub):
    client, root, run, _ = hub
    pending = dict(run_id=RID, seq=7, task=TASK, kind="blocked")
    put(root / ".coord/auto-runs" / (FIRST + ".json"), cycle(
        end_reason="manual", pending=[pending], journal_end=0, events=[event(OFF, "off", reason="manual")]))
    run.rename(run.parent / "unlinked")
    r = read(client)
    assert r["window"] == "closed" and r["stop"]["reason"] == "manual"
    assert r["pending_at_stop"] == [pending] and r["warnings"]
    assert not r["questions"] and not r["tasks"]


def test_no_data_and_foreign_run_do_not_expose_evidence(hub):
    client, root, run, _ = hub
    other = root.parent / "outside"
    put(run / "run.json", dict(run_id=RID, repo_path=str(other), task_id=TASK, started_ts=START))
    put(run / "control/002-question.json", dict(seq=2, ts=ASK, message="do not expose"))
    put(root / ".coord/auto-runs" / (FIRST + ".json"), cycle(
        pending=[dict(run_id=RID, task=TASK, seq=1, kind="blocked")],
        events=[event(START, "dispatch", run_id=RID), event(OFF, "off", reason="usage-cap")]))
    r = read(client)
    assert not r["tasks"] and not r["questions"] and not r["pending_at_stop"]
    assert "do not expose" not in str(r) and RID not in str(r)
    (root / ".coord").rename(root / "legacy")
    assert not read(client, window="since-review")["available"]
    assert "receipt" not in read(client, window="since-review")


def test_usage_boundaries_and_later_account_query(hub):
    client, root, _, _ = hub
    c = root / ".coord"
    put(c / "auto-last", "client: codex\ncodex-cap: 15\n")
    put(c / "auto-usage", f"codex\t20\t{END}\n")
    put(c / "auto-log.md", f"### {OFF} | lane - | - | usage-cap | auto\n"
        "weekly Codex usage 15% is at or above the cap 15%; auto mode switched off (driver test).\n")
    data = read(client)
    assert data["usage_at_stop"][0]["used"] == data["usage_at_stop"][0]["cap"] == 15
    assert data["snapshot"]["usage"][0]["used"] == 20
    assert not data["usage_at_start"]
    first = dict(name="all", used="7", cap="50", at=START)
    last = dict(name="codex", used="16", cap="15", at=OFF)
    events = [event(START, "on", "claude", usage=[first]),
              event(OFF, "off", reason="usage-cap", usage=[first, last])]
    record = cycle(events=events)
    put(c / "auto-runs" / (FIRST + ".json"), record)
    data = read(client)
    assert [r["used"] for r in data["usage_at_start"]] == [7]
    assert [r["used"] for r in data["usage_at_stop"]] == [16]
    assert data["snapshot"]["usage"][0]["used"] == 20
    events[-1]["usage"] = [dict(last, at=END)]
    put(c / "auto-runs" / (FIRST + ".json"), record)
    assert read(client)["usage_at_stop"] == []


def test_reconciled_dispatch_before_open_uses_only_the_on_sample(hub):
    client, root, _, _ = hub
    path = root / ".coord" / "auto-runs" / (FIRST + ".json")
    sample = dict(name="codex", used="20", cap="25", at=START)
    events = [event(START, "dispatch", reason="reconciled", run_id=RID),
              event("2026-01-01T22:00:00Z", "on", usage=[sample]),
              event(ASK, "usage", usage=[dict(sample, used="21", at=ASK)]),
              event(OFF, "off", reason="usage-cap")]
    record = cycle(events=events, partial=True)
    put(path, record)
    assert [r["used"] for r in read(client)["usage_at_start"]] == [20]
    events[0]["reason"] = "other"
    put(path, record)
    assert read(client)["usage_at_start"] == []
    events[0]["reason"] = "reconciled"
    events[1]["usage"] = [dict(sample, at=ASK)]
    put(path, record)
    assert read(client)["usage_at_start"] == []
