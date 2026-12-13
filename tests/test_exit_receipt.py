"""Real, offline child processes exercising the durable Hub exit boundary."""
import json
import sys

import pytest

from orch_hub import runs
from orch_hub.exit_receipt import read_exit
from test_runs import TASK_ID, make_manager, make_repo, only_status, read_record


@pytest.mark.parametrize("code", [0, 19, -15])
def test_new_manager_retrieves_exit_of_the_same_run(tmp_path, monkeypatch, code):
    # Run a disposable local Python script in place of caffeinate + Mandrel.
    monkeypatch.setattr(runs, "CAFFEINATE", ())
    repo = make_repo(tmp_path)
    python = repo.path / runs.ORCHESTRATOR_PYTHON
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    (repo.path / runs.ORCHESTRATOR_SCRIPT).write_text(
        "import os, sys\n"
        "print('fixture', flush=True)\n"
        + (f"os.kill(os.getpid(), {-code})\n" if code < 0 else f"sys.exit({code})\n")
    )
    first, _, _ = make_manager(tmp_path, spawner=runs._default_spawner)
    record = first.start_run(repo, TASK_ID)
    directory = first.runs_dir / record.run_id
    assert first._procs.pop(record.run_id).wait(timeout=10) == code
    assert "fixture" in (directory / "spawn.out").read_text()
    # A receipt alone must never release the lane while the PID is live.
    alive, _, _ = make_manager(tmp_path, pid_probe=lambda pid: True)
    assert only_status(alive).record.ended_ts is None
    observations = []
    monkeypatch.setattr(runs, "settle_protocol",
                        lambda *args, **kw: observations.append(kw["end_observed"]))
    second, _, _ = make_manager(tmp_path)
    assert only_status(second).record.exit_code == code
    assert observations == [False]
    assert read_record(second, record.run_id)["exit_code"] == code
    assert json.loads((directory / "events.jsonl").read_text().splitlines()[-1])["exit_code"] == code
    receipt = directory / "exit.json"
    saved = json.loads(receipt.read_text())
    receipt.unlink()
    assert only_status(second).record.exit_code == code
    assert read_exit(directory, record) is None
    for invalid in (dict(pid=0), dict(run_id="other"), dict(cwd="/"), dict(argv_sha256=""),
                    dict(exit_code=False), dict(exit_code="0"), dict(exit_code=256), dict(version=2)):
        receipt.write_text(json.dumps({**saved, **invalid}))
        assert read_exit(directory, record) is None
    for invalid in ("{}", "{", "[]" + " "*5000):
        receipt.write_text(invalid)
        assert read_exit(directory, record) is None
    receipt.unlink()
    original = tmp_path / "original"
    original.write_text(json.dumps(saved))
    receipt.symlink_to(original)
    assert read_exit(directory, record) is None
