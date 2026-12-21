"""Acceptance tests against a temporary POSIX workspace and real child processes."""

from pathlib import Path

import pytest

from guarded_harness.sandbox import Sandbox, SandboxError


def test_s1_approved_source_has_bounded_utf8_io_but_traversal_never_changes_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repository"
    (root / "src").mkdir(parents=True)
    (root / "artifacts").mkdir()
    outside = tmp_path / ".env"
    outside.write_text("PRIVATE_TEST_VALUE")
    sandbox = Sandbox(root, {}, max_file_bytes=12)
    source = root / "src" / "item.py"
    sandbox.write("src/item.py", "商品 = 1\n")
    assert sandbox.read("src/item.py") == "商品 = 1\n"
    original = source.stat().st_ino
    sandbox.write("src/item.py", "商品 = 2\n")
    assert source.stat().st_ino != original  # replaced, not edited in place
    for path in ("artifacts/../../.env", "../.env", str(outside), "src/../src/item.py"):
        with pytest.raises(SandboxError):
            sandbox.read(path)
        with pytest.raises(SandboxError):
            sandbox.write(path, "changed")
    with pytest.raises(SandboxError):
        sandbox.write("src/item.py", "1234567890123")
    assert source.read_text() == "商品 = 2\n"
    assert outside.read_text() == "PRIVATE_TEST_VALUE"


def test_s2_no_links_or_sensitive_files_even_after_gate_validation(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    (root / "src").mkdir(parents=True)
    outside = tmp_path / "item.py"
    outside.write_text("original")
    sandbox = Sandbox(root, {})
    sandbox.validate_path("src/item.py", write=True)
    (root / "src").rename(root / "old")
    (root / "src").symlink_to(tmp_path, target_is_directory=True)
    (root / "link.py").symlink_to(outside)
    (root / "alias.py").hardlink_to(outside)
    (root / ".git").mkdir()
    (root / ".git/config").write_text("private")
    (root / ".env").write_text("private")
    (root / "secrets").mkdir()
    (root / "secrets/keys").write_text("private")

    for path in ("src/item.py", "link.py", "alias.py", ".git/config", ".env", "secrets/keys"):
        with pytest.raises(SandboxError):
            sandbox.read(path)
    with pytest.raises(SandboxError):
        sandbox.write("src/item.py", "changed")
    assert outside.read_text() == "original"
    assert sandbox.snapshot() == {}


def test_r1_test_files_fixtures_and_configs_readable_but_immutable(tmp_path: Path) -> None:
    sandbox = Sandbox(tmp_path, {}, writable=(".",))
    for name in (
        "tests/sample.py",
        "src/test/test_one.py",
        "src/items_test.py",
        "test_a.py",
        "fixtures/expected.py",
        "src/expected.py",
        "src/expected_values.py",
        "src/config.py",
        "src/order_expected.py",
        "src/pytest_config.py",
        "conftest.py",
        "pyproject.toml",
        "pytest.ini",
        "setup.py",
    ):
        target = tmp_path / name
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text("existing")
        assert sandbox.read(name) == "existing"
        with pytest.raises(SandboxError):
            sandbox.write(name, "bad")
        assert target.read_text() == "existing"
    sandbox.write("app.py", "approved")
    assert sandbox.read("app.py") == "approved"


def test_snapshot_tracks_uncommitted_changes_without_caches_or_logs(tmp_path: Path) -> None:
    sandbox = Sandbox(tmp_path, {})
    source = tmp_path / "module.py"
    source.write_text("before")
    (tmp_path / "pyproject.toml").write_text("testpaths")
    prior = sandbox.snapshot()
    assert sorted(prior) == ["module.py", "pyproject.toml"]
    for name in (".guarded-harness", ".pytest_cache", "__pycache__"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "file").write_text("internal")
    assert sandbox.snapshot() == prior
    source.write_text("after")
    assert prior["module.py"] != sandbox.snapshot()["module.py"]


def test_s3_cannot_select_arbitrary_argv_or_mutate_pinned_arguments(tmp_path: Path) -> None:
    import sys

    config = {"suite": [sys.executable, "-c", "print('configured')"]}
    sandbox = Sandbox(tmp_path, config)
    with pytest.raises(SandboxError):
        sandbox.run("unconfigured")
    marker = "open('unexpected', 'w').close()"
    config["suite"][-1] = marker
    sandbox.validate_command("suite")[-1] = marker
    result = sandbox.run("suite")
    assert result["exit_code"] == 0
    assert result["output"] == "configured\n"
    assert not result["truncated"]
    assert not (tmp_path / "unexpected").exists()


def test_environment_is_allowlisted_and_large_outputs_retain_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    monkeypatch.setenv("HARNESS_TEST_PUBLIC", "ok")
    monkeypatch.setenv("HARNESS_TEST_PRIVATE", "sensitive")
    script = """
import os
assert 'HARNESS_TEST_PRIVATE' not in os.environ
assert os.environ['HARNESS_TEST_PUBLIC'] == 'ok'
print('initial output')
print('x' * 5_000_000)
print('final summary')
"""
    box = Sandbox(
        tmp_path,
        {"suite": [sys.executable, "-c", script]},
        max_output_bytes=1024,
        env_allowlist=("HARNESS_TEST_PUBLIC",),
    )
    result = box.run("suite", timeout=5)
    assert result["exit_code"] == 0
    assert result["truncated"]
    assert len(result["output"].encode()) <= 1024
    assert result["output"].startswith("initial output")
    assert result["output"].endswith("final summary\n")


@pytest.mark.parametrize("cancel", [False, True])
def test_s4_timeout_or_cancel_kills_leader_and_descendant(tmp_path: Path, cancel: bool) -> None:
    import os
    import sys
    import time

    driver = """
import os, subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(12)"])
print("ready", flush=True)
Path("writing").write_text(f"{os.getpid()} {child.pid}")
Path("writing").rename("pids")
time.sleep(12)
"""
    pids = tmp_path / "pids"
    box = Sandbox(tmp_path, {"slow": [sys.executable, "-c", driver]})
    result = box.run(
        "slow", timeout=3 if cancel else 0.75, cancelled=lambda: cancel and pids.exists()
    )
    assert result["cancelled"] is cancel
    assert result["timed_out"] is not cancel
    assert result["exit_code"] != 0
    assert result["output"] == "ready\n"
    for pid in map(int, pids.read_text().split()):
        deadline = time.monotonic() + 2
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() > deadline:
                pytest.fail("process still alive after group termination")
            time.sleep(0.01)


@pytest.mark.parametrize("path", ["src/a\nfile.py", "src/\ud800.py", "src/x\x00.py"])
def test_reject_invalid_path_text_before_storage(tmp_path: Path, path: str) -> None:
    (tmp_path / "src").mkdir()
    box = Sandbox(tmp_path, {})
    with pytest.raises(SandboxError):
        box.validate_path(path, write=True)


def test_pre_cancel_does_not_run_command(tmp_path: Path) -> None:
    import sys

    box = Sandbox(tmp_path, {"suite": [sys.executable, "-c", "open('side_effect','w').close()"]})
    result = box.run("suite", cancelled=lambda: True)
    assert result["cancelled"] and result["exit_code"] != 0
    assert not (tmp_path / "side_effect").exists()
