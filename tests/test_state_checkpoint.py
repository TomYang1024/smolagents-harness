import json
import os
import sqlite3

import pytest

from guarded_harness.checkpoint import restore
from guarded_harness.harness import Harness
from guarded_harness.state_store import Conflict, Run


def test_c2_precedes_drift():
    run = Run(".", "fix", "repair", pending={"status": "executing", "action_id": "1"})
    restore(run, {"src/new.py": "changed"})
    assert run.pending["status"] == "unknown"
    assert run.state == "UNKNOWN_RESULT"
    assert run.drift


def pending(tmp_path, app, more=None):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    path = repo / "src" / "x.py"
    path.write_text("x=1")
    write = {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "a",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"path": "src/x.py", "content": "x=2"}),
                },
            }
        ],
    }
    r = app.start(repo, "fix", "repair", {}, [write, *(more or [])])
    assert r.state == "WAITING_APPROVAL" and path.read_text() == "x=1"
    return r.run_id, r.pending["action_id"], path


@pytest.mark.parametrize("applied", [True, False])
def test_c2_unresolved_intent_survives_real_process_exit(tmp_path, applied):
    import subprocess
    import sys

    home = tmp_path / "store"
    with Harness(home) as app:
        rid, aid, path = pending(tmp_path, app)
        app.control(rid, "approve", aid, "reviewed source diff")
    # Kill the worker at the external effect boundary. No production fault flags.
    script = """
import os,sys
from pathlib import Path
from guarded_harness.sandbox import Sandbox
from guarded_harness.harness import Harness
original=Sandbox.write
def interrupt(self, path, content):
    if sys.argv[3]=='yes':
        original(self,path,content)
    os._exit(77)
Sandbox.write=interrupt
with Harness(Path(sys.argv[1])) as app:
    app.resume(sys.argv[2])
"""
    p = subprocess.run(
        [sys.executable, "-c", script, str(home), rid, "yes" if applied else "no"], timeout=20
    )
    assert p.returncode == 77
    with Harness(home) as app:
        inode = path.stat().st_ino
        assert app.resume(rid).state == "UNKNOWN_RESULT"
        assert app.resume(rid).state == "UNKNOWN_RESULT"
        with pytest.raises(Conflict):
            app.control(rid, "replan", reason="not yet")
        if applied:
            r = app.control(rid, "applied", aid, "checked content")
            assert not r.drift
            r = app.resume(rid)
            assert path.read_text() == "x=2" and inode == path.stat().st_ino
            assert r.used["tools"] == 1
        else:
            r = app.control(rid, "not-applied", aid, "checked file")
            assert app.resume(rid).state == "WAITING_APPROVAL"
            with pytest.raises(Conflict):
                app.control(rid, "approve", aid, "reviewed source diff")
            app.control(rid, "approve", r.pending["action_id"], "rechecked diff")
            app.resume(rid)
            assert path.read_text() == "x=2"


def test_c4_and_replan(tmp_path):
    with Harness(tmp_path / "store") as app:
        rid, aid, path = pending(tmp_path, app)
        approved = app.control(rid, "approve", aid, "reviewed source diff")
        path.write_text("x=3")
        assert app.resume(rid).state == "REVIEW"
        assert app.inspect(rid)["changed"] == ["src/x.py"]
        r = app.control(rid, "replan", reason="new version")
        assert r.used == approved.used and not r.pending
        assert path.read_text() == "x=3"
        assert app.control(rid, "cancel", reason="done").state == "CANCELLED"
        with pytest.raises(Conflict):
            app.resume(rid)


def test_no_replay_after_reject(tmp_path):
    with Harness(tmp_path / "store") as app:
        rid, aid, path = pending(tmp_path, app)
        app.control(rid, "reject", aid, "no")
        app.resume(rid)
        assert path.read_text() == "x=1"
        rows = app.store.audit(rid)
        assert [x for x in rows if x["event"] == "operator.reject"]
        assert not [x for x in rows if x["event"] == "tool.start"]


@pytest.mark.parametrize("event", ["gate", "tool.result"])
def test_critical_audit_fault(tmp_path, event, monkeypatch):
    with Harness(tmp_path / "store") as app:
        rid, aid, path = pending(tmp_path, app)
        app.control(rid, "approve", aid, "reviewed source diff")
        original = app.store.save

        def refuse(run, kind, **fields):
            if kind == event:
                raise sqlite3.OperationalError("unavailable")
            original(run, kind, **fields)

        monkeypatch.setattr(app.store, "save", refuse)
        r = app.resume(rid)
        assert path.read_text() == ("x=1" if event == "gate" else "x=2")
        assert r.state == ("PAUSED" if event == "gate" else "UNKNOWN_RESULT")


def test_approval_and_resume_cannot_cross_runs(tmp_path):
    with Harness(tmp_path / "state") as app:
        rid, aid, path = pending(tmp_path, app)
        another = app.start(path.parents[1], "q", "understand", {}, [])
        with pytest.raises(Conflict):
            app.control(another.run_id, "approve", aid, "reviewed source diff")
        assert app.store.load(rid).pending["status"] == "pending"
        assert not any(row.get("action_id") == aid for row in app.store.audit(another.run_id))
        app.control(rid, "approve", aid, "reviewed source diff")
        with app.store.exclusive(rid), pytest.raises(Conflict):
            app.resume(rid)
        assert path.read_text() == "x=1"


def test_approval_wait_excluded_from_active_time(tmp_path, monkeypatch):
    from guarded_harness import harness

    now = [3.0]
    monkeypatch.setattr(harness.time, "monotonic", lambda: now[0])
    with Harness(tmp_path / "store") as app:
        rid, aid, path = pending(tmp_path, app)
        now[0] += 6000
        app.control(rid, "approve", aid, "reviewed source diff")
        run = app.resume(rid)
        assert run.used["seconds"] == 0 and run.used["tools"] == 1
        assert path.read_text() == "x=2"


@pytest.mark.parametrize("verb", ["approve", "reject"])
@pytest.mark.parametrize("reason", ["", "   "])
def test_approval_requires_reason_before_state_change(tmp_path, verb, reason):
    with Harness(tmp_path / "store") as app:
        rid, aid, path = pending(tmp_path, app)
        with pytest.raises(Conflict, match="reason"):
            app.control(rid, verb, aid, reason)
        assert app.store.load(rid).state == "WAITING_APPROVAL"
        assert path.read_text() == "x=1"
        app.control(rid, verb, aid, "  checked fixture  ")
        event = app.store.audit(rid)[-1]
        assert (event["actor"], event["action_id"], event["note"]) == (
            f"uid:{os.getuid()}",
            aid,
            "checked fixture",
        )
        assert "checked fixture" not in (tmp_path / "store" / "events.jsonl").read_text()


def test_legacy_wait_at_tool_limit_stops_before_approval(tmp_path):
    with Harness(tmp_path / "store") as app:
        rid, aid, path = pending(tmp_path, app)
        r = app.store.load(rid)
        r.config["limits"]["tools"] = 1
        app.store.save(r, "legacy.fixture")
        result = app.control(rid, "approve", aid, "reviewed old checkpoint")
        assert result.state == "STOPPED" and result.reason == "LIMIT_TOOLS"
        assert not result.pending
        assert path.read_text() == "x=1"
        assert not any(e["event"] == "operator.approve" for e in app.store.audit(rid))


def test_audit_failure_has_priority_over_logging_degradation(tmp_path, monkeypatch):
    from observability_sdk import JsonlSink, Observability

    with (
        Observability(sinks=[JsonlSink(tmp_path)]) as obs,
        Harness(tmp_path / "store", observability=obs) as app,
    ):
        rid, aid, path = pending(tmp_path, app)
        app.control(rid, "approve", aid, "controlled failure")
        save = app.store.save

        def fail_critical(run, event, **fields):
            if event == "gate":
                raise sqlite3.OperationalError("store fail")
            save(run, event, **fields)

        monkeypatch.setattr(app.store, "save", fail_critical)
        result = app.resume(rid)
        assert obs.failures and result.state == "PAUSED"
        assert result.reason == "AUDIT_UNAVAILABLE" and path.read_text() == "x=1"
        assert not any(e["event"] == "tool.start" for e in app.store.audit(rid))
