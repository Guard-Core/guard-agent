import os
import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent


def test_a_started_sync_agent_is_stopped_before_another_file_resets_the_singleton() -> (
    None
):
    """The factory test and a file whose fixture clears the sync singleton.

    The loop thread does not reference its handler, so a handler dropped from
    the singleton slot while running can no longer be found and stopped at the
    end of the session.
    """
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_client.py::TestGuardAgentHandler::test_factory_function",
            "tests/test_logging_utils.py",
            "-p",
            "no:cacheprovider",
            "--no-cov",
            "-q",
        ],
        cwd=_REPO,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "threads the tests left running" not in run.stderr
