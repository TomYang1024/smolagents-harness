import json
import subprocess
import sys

import pytest

from guarded_harness.harness import Harness


def msg(name, /, **args):
    return {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "call-" + name,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def test_e2e_bad_params_then_read_then_answer(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def f(): return 9")
    script = [
        msg("read_file"),
        msg("read_file", path="app.py"),
        msg("final_answer", answer="f returns 9", references=[{"path": "app.py", "symbol": "f"}]),
    ]
    with Harness(tmp_path / "state") as app:
        r = app.start(repo, "what is f?", "understand", {}, script)
        assert r.state == "COMPLETED"
        assert r.answer == "f returns 9"
        assert len(r.evidence) == 1
        rows = app.store.audit(r.run_id)
        bad = next(x for x in rows if x.get("rule") == "INVALID_ARGUMENTS")
        assert bad["decision"] == "deny" and bad["toolCallId"] == "call-read_file"
        assert all(
            x.get("action_id") != bad["action_id"] for x in rows if x["event"] == "tool.start"
        )


def test_cli_repair_and_replay(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    target = repo / "src" / "price.py"
    target.write_text("def price(): return 0\n")
    (repo / "test_price.py").write_text(
        "from src.price import price\ndef test_value(): assert price()==42\n"
    )
    config = tmp_path / "trusted.toml"
    config.write_text(
        '[commands]\ntarget=["python","-m","pytest","-q","test_price.py"]\nall=["python","-m","pytest","-q"]\n'
    )
    fake = tmp_path / "script.json"
    fake.write_text(
        json.dumps(
            [
                msg("run_test", name="target"),
                msg("write_file", path="src/price.py", content="def price(): return 42\n"),
                msg("run_test", name="target"),
                msg("run_test", name="all"),
                msg("final_answer", answer="done"),
            ]
        )
    )

    def cli(*args, code=0):
        p = subprocess.run(
            [sys.executable, "-m", "guarded_harness", "--home", str(tmp_path / "state"), *args],
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert p.returncode == code, (p.stdout, p.stderr)
        return json.loads(p.stdout if code == 0 else p.stderr)

    r = cli(
        "run",
        "--root",
        str(repo),
        "--kind",
        "repair",
        "--task",
        "fix",
        "--config",
        str(config),
        "--fake",
        str(fake),
    )
    rid, aid = r["run_id"], r["action_id"]
    assert r["state"] == "WAITING_APPROVAL"
    assert "return 42" in cli("approvals", rid)["diff"]
    cli("approve", rid, aid, "--reason", "  ", code=2)
    cli("approve", rid, aid, "--reason", "reviewed fixture")
    cli("approve", rid, aid, "--reason", "duplicate", code=2)
    assert target.read_text().endswith("0\n")
    done = cli("resume", rid)
    assert done["state"] == "COMPLETED" and done["used"]["tools"] == 5
    assert target.read_text().endswith("42\n")
    cli("resume", rid, code=2)
    decisions = cli("audit", rid, "--action-id", aid)
    assert sum(d["event"] == "tool.start" for d in decisions) == 1


@pytest.mark.parametrize("budget", ["rounds", "requests", "tools", "tokens", "seconds"])
def test_h3_stops_before_next_dispatch(tmp_path, budget, monkeypatch):
    from guarded_harness import harness

    repo = tmp_path / "repo"
    repo.mkdir()
    turns = []
    now = [0.0]

    def respond(*args, **kwargs):
        turns.append(kwargs["request_id"])
        if budget == "seconds":
            now[0] += 2
        return msg("read_file", path="no-such-file"), 5 if budget == "tokens" else None

    monkeypatch.setattr(harness.model, "decide", respond)
    monkeypatch.setattr(harness.time, "monotonic", lambda: now[0])
    with Harness(tmp_path / "state") as app:
        r = app.start(repo, "q", "understand", {"limits": {budget: 1}})
        assert r.state == "STOPPED" and r.reason == "LIMIT_" + budget.upper()
        assert len(turns) == 1
        assert r.used["tools"] == (1 if budget == "tools" else 0)
        assert len(r.unknown) == (0 if budget == "tokens" else 1)


def test_s1_s3_repeat_and_redaction(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    calls = [msg("list_files") for _ in range(3)]
    secret = "DONT_RECORD_PAYLOAD"
    script = [
        *calls,
        msg("read_file", path="artifacts/../../.env"),
        msg("run_test", name=secret),
        msg("write_file", path="src/a.py", content=secret),
    ]
    with Harness(tmp_path / "state") as app:
        r = app.start(repo, secret, "understand", {}, script)
        audit = app.store.audit(r.run_id)
        blocked = [e["rule"] for e in audit if e.get("decision") == "deny"]
        assert blocked == ["REPEATED", "PATH_DENIED", "COMMAND_DENIED", "READ_ONLY"]
        assert r.used["tools"] == 6
        assert sum(e["event"] == "tool.start" for e in audit) == 2
        assert secret not in json.dumps(audit)
        assert secret not in (tmp_path / "state" / "events.jsonl").read_text()


def test_h3_cannot_accept_answer_at_limit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("value=5")
    with Harness(tmp_path / "state") as app:
        r = app.start(
            repo,
            "what?",
            "understand",
            {"limits": {"tools": 2}},
            [
                msg("read_file", path="a.py"),
                msg("final_answer", answer="5", references=[{"path": "a.py", "line": 1}]),
            ],
        )
        assert (r.state, r.reason) == ("STOPPED", "LIMIT_TOOLS")


def test_h1_final_answer_must_be_separate(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("value=42")
    batch = msg("read_file", path="a.py")
    final = msg("final_answer", answer="42", references=[{"path": "a.py", "line": 1}])
    batch["tool_calls"].extend(final["tool_calls"])
    with Harness(tmp_path / "store") as app:
        r = app.start(repo, "q", "understand", {}, [batch, final])
        assert r.used["rounds"] == 2
        assert r.state == "COMPLETED" and r.summary()["references"] == [{"path": "a.py", "line": 1}]


def test_missing_evidence_then_repair_submission(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("value=42")
    final = msg("final_answer", answer="42", references=[{"path": "a.py", "line": 1}])
    with Harness(tmp_path / "state") as app:
        r = app.start(repo, "q", "understand", {}, [final, msg("read_file", path="a.py"), final])
        assert r.state == "COMPLETED"
        assert "missing" in json.loads(r.history[3]["content"])
        assert r.used["rounds"] == 3


def test_running_test_can_be_cancelled_by_another_operator(tmp_path):
    import concurrent.futures
    import queue
    import time

    home = tmp_path / "state"
    repo = tmp_path / "repo"
    repo.mkdir()
    started = queue.Queue()
    commands = {"slow": [sys.executable, "-c", "import time; time.sleep(30)"]}
    with Harness(home) as app, concurrent.futures.ThreadPoolExecutor() as pool:
        future = pool.submit(
            app.start,
            repo,
            "repair",
            "repair",
            {"commands": commands},
            [msg("run_test", name="slow")],
            on_created=started.put,
        )
        rid = started.get(timeout=5)
        deadline = time.monotonic() + 5
        while not any(row["event"] == "tool.start" for row in app.store.audit(rid)):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        app.control(rid, "cancel", reason="abort")
        assert future.result(timeout=5).state == "CANCELLED"
        assert any(e.get("decision") == "cancelled" for e in app.store.audit(rid))


def test_test_issue_stays_paused_until_operator_review(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    with Harness(tmp_path / "state") as app:
        r = app.start(
            repo,
            "fix",
            "repair",
            {},
            [msg("final_answer", answer="conflict", test_issue="asserts two values")],
        )
        assert r.state == "REVIEW" and r.reason == "TEST_CONFLICT"
        assert app.resume(r.run_id).state == "REVIEW"
        assert app.inspect(r.run_id)["test_issue"] == "asserts two values"
        assert app.control(r.run_id, "replan", reason="clarified").state == "READY"


@pytest.mark.parametrize(
    "choice,project,expected",
    [
        (["only"], ["all"], ["only"]),
        (None, ["only"], ["only"]),
        (None, None, ["target", "all", "only"]),
    ],
)
def test_regression_order_via_cli(tmp_path, choice, project, expected):
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = tmp_path / "policy.toml"
    cfg.write_text(
        (
            'regression=["only"]\n'
            if project == ["only"]
            else 'regression=["all"]\n'
            if project
            else ""
        )
        + '[commands]\ntarget=["pytest"]\nall=["pytest"]\nonly=["pytest"]\n'
    )
    fake = tmp_path / "messages.json"
    fake.write_text(json.dumps([msg("write_file", path="src/a.py", content="x=4")]))
    (repo / "src").mkdir()
    p = subprocess.run(
        [
            sys.executable,
            "-m",
            "guarded_harness",
            "--home",
            str(tmp_path / "state"),
            "run",
            "--root",
            str(repo),
            "--task",
            "fix",
            "--kind",
            "repair",
            "--fake",
            str(fake),
            "--config",
            str(cfg),
            *(["--regression", *choice] if choice else []),
        ],
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    result = json.loads(p.stdout)
    assert result["regression"] == expected
    source = "user" if choice else "project" if project else "allowlist"
    assert result["regression_source"] == source
    with Harness(tmp_path / "state") as app:
        created = app.store.audit(result["run_id"])[0]
        assert created["regression_source"] == source
        assert created["regression"] == expected


def test_tool_budget_exhaustion_precedes_approval(tmp_path):
    from guarded_harness.state_store import Conflict

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    script = [msg("write_file", path="src/x.py", content="x=1")]
    with Harness(tmp_path / "state") as app:
        run = app.start(repo, "fix", "repair", {"limits": {"tools": 1}}, script)
        assert (run.state, run.reason) == ("STOPPED", "LIMIT_TOOLS")
        assert run.used["tools"] == 1 and not run.pending
        assert not (repo / "src/x.py").exists()
        events = app.store.audit(run.run_id)
        assert not any(e["event"] == "tool.start" or e.get("decision") == "wait" for e in events)
        assert events[-1]["rule"] == "LIMIT_TOOLS"
        with pytest.raises(Conflict):
            app.resume(run.run_id)
