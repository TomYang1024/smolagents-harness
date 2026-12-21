"""Optional distribution test using an isolated environment built by uv."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(not os.environ.get("TEST_WHEEL"), reason="set TEST_WHEEL=1 for packaging")
def test_clean_wheel_install(tmp_path):
    uv = shutil.which("uv")
    assert uv
    root = Path(__file__).resolve().parents[1]
    subprocess.run([uv, "build", "--wheel", "--out-dir", str(tmp_path)], cwd=root, check=True)
    subprocess.run([uv, "venv", "--python", sys.executable, ".venv"], cwd=tmp_path, check=True)
    executable = tmp_path / ".venv/bin/python"
    wheel = next(tmp_path.glob("*.whl"))
    subprocess.run(
        [uv, "pip", "install", "--python", str(executable), str(wheel)], cwd=tmp_path, check=True
    )
    subprocess.run(
        [
            str(executable),
            "-I",
            "-c",
            """
import importlib.util
import logging
import threading
from pathlib import Path
before = (logging.root.handlers[:], threading.active_count(), set(Path().iterdir()))
from observability_sdk import JsonlSink, Observability
assert before == (logging.root.handlers[:], threading.active_count(), set(Path().iterdir()))
assert not any(importlib.util.find_spec(p) for p in
               ["provider_sdk","agent_tools","smolagents","opentelemetry.sdk","structlog"])
import observability_sdk
assert Path(observability_sdk.__file__).with_name("py.typed").is_file()
with Observability(sinks=[JsonlSink("runtime.jsonl")]) as obs:
    obs.bind(run_id="one").event("started")
assert "started" in Path("runtime.jsonl").read_text()
""",
        ],
        cwd=tmp_path,
        check=True,
    )
