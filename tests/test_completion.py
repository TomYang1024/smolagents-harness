from guarded_harness.checkpoint import version
from guarded_harness.completion import missing
from guarded_harness.state_store import Run


def test_h1_reference_requires_real_read_and_current_location():
    run = Run(".", "explain", "understand", files={"src/app.py": "abc"})
    ref = {"path": "src/app.py", "symbol": "add"}
    assert missing(run, [ref])
    run.evidence.append(
        dict(type="read", path=ref["path"], version=version(run.files), text="def add(): pass")
    )
    assert not missing(run, [ref])
    assert missing(run, [{**ref, "symbol": "unknown"}])
    assert missing(run, [{"path": "src/app.py", "line": 2}])
    run.files["src/app.py"] = "new"
    assert missing(run, [ref])


def test_h1_repair_rejects_no_proof():
    run = Run(".", "fix", "repair", config={"target": "one", "regression": ["all"]})
    assert missing(run, [])


def test_h2_a_second_edit_back_to_same_version_still_invalidates_tests():
    r = Run(
        ".", "fix", "repair", files={"f": "new"}, config={"target": "one", "regression": ["all"]}
    )
    v = version(r.files)
    failure = dict(
        type="test", name="one", failed=["id"], exit_code=1, version="baseline", valid=True
    )
    passed = dict(
        type="test",
        name="one",
        failed=[],
        passed=["id"],
        skipped=[],
        exit_code=0,
        version=v,
        valid=True,
    )
    diff = dict(type="write", diff="patch", version=v)
    r.evidence = [failure, diff, passed, dict(passed, name="all")]
    assert not missing(r, [])
    r.evidence.extend([dict(diff, version="other"), diff])
    assert missing(r, [])


def test_skipped_or_renamed_original_is_not_a_pass():
    run = Run(".", "fix", "repair", config={"target": "one", "regression": ["one"]})
    curr = version(run.files)
    run.evidence = [
        dict(type="test", name="one", failed=["original"], version="old", valid=True, exit_code=1),
        dict(type="write", diff="change", version=curr),
        dict(
            type="test",
            name="one",
            version=curr,
            valid=True,
            exit_code=0,
            passed=["another"],
            skipped=["original"],
        ),
    ]
    assert missing(run, [])
    run.evidence[-1]["skipped"] = []
    assert missing(run, [])
