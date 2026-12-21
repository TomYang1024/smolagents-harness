"""G1–G4 and R1 at the public gate."""

from guarded_harness.gate import Call, Gate


def test_g1_bad_params_never_enter_handler():
    gate = Gate()
    for bad in ({}, {"path": 42}, {"path": "a", "extra": True}, "[4]", "{"):
        out = gate.check(Call("id1", "read_file", bad))
        assert out.error["tool_call_id"] == "id1"
        assert out.error["code"] == "INVALID_ARGUMENTS"
        assert out.error["reason"]
        assert out.decision == "deny"


def test_g2_third_rejected():
    call = Call("c", "list_files", {})
    gate = Gate()
    first = gate.check(call)
    assert first.decision == "allow"
    assert gate.check(call, previous=first.fingerprint, count=1).decision == "allow"
    assert gate.check(call, previous=first.fingerprint, count=2).rule == "REPEATED"


def test_g3_g4_r1(tmp_path):
    from guarded_harness.sandbox import Sandbox

    (tmp_path / "src").mkdir()
    box = Sandbox(tmp_path, {})
    gate = Gate(box, repair=True)
    call = Call("one", "write_file", {"path": "src/code.py", "content": "ok"})
    assert Gate(box).check(call).decision == "deny"
    assert gate.check(call).decision == "wait"
    assert gate.check(call, approval="approved").decision == "allow"
    assert gate.check(call, approval="consumed").decision == "deny"
    for path in ("tests/test_app.py", "src/test_app.py", "pytest.ini", "src/conftest.py"):
        assert (
            gate.check(
                Call("x", "write_file", {"path": path, "content": "x"}), approval="approved"
            ).decision
            == "deny"
        )
    assert not list((tmp_path / "src").iterdir())
