"""Shared subprocess policy for delivery and candidate verification."""
import os
from pathlib import Path
import shlex
import signal
import subprocess
import tempfile
import time

from . import config

VERIFY_LOG_LIMIT = 256 * 1024


def execute(cwd: Path, cmd: str, timeout_sec: int, log_path: Path) -> dict:
    """Run argv directly, without inherited Git overrides or model credentials."""
    env = {
        k: v for k, v in config.sanitize_env_for_verify().items()
        if not k.startswith("GIT_") and k.upper().split("_")[-1] != "TOKEN"
    }
    try:
        argv = shlex.split(cmd)
        if not argv or timeout_sec <= 0:
            raise ValueError("Invalid verification configuration")
        # Spool rather than holding arbitrarily large test output in memory.
        with tempfile.TemporaryFile(dir=config.temp_dir()) as output:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            )
            try:
                code = proc.wait(timeout=timeout_sec)
                outcome = "pass" if code == 0 else "env_error" if code in (126, 127) else "test_failed"
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    time.sleep(0.5)
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                outcome, code = "timeout", -1
            output.seek(0)
            clipped = output.read(VERIFY_LOG_LIMIT)
            if output.read(1):
                clipped += b"\n[... output truncated at 256 KiB ...]\n"
            log_path.write_text(config.redact_secrets(clipped.decode(errors="replace")), encoding="utf-8")
        return dict(outcome=outcome, exit_code=code)
    except (OSError, ValueError) as exc:
        error = f"Verification command error ({type(exc).__name__})"
        log_path.write_text(error + "\n", encoding="utf-8")
        return dict(outcome="env_error", exit_code=None, error=error)
