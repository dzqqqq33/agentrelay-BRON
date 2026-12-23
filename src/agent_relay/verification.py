"""Run trusted local candidate checks with a bounded, redacted diagnostic log."""
from . import config
import os
from pathlib import Path
import re
import selectors
import shlex
import signal
import subprocess
import time

VERIFY_LOG_LIMIT = 256 * 1024
_SECRET_ENV = re.compile(r"^GIT_|TOKEN$|API_?KEY|SECRET|PASSWORD|PRIVATE_KEY|BEARER", re.I)
_SECRET_VALUE = re.compile(
    r"\b(?:sk-|ghp_|github_pat_|AIza|AKIA|eyJ)[\w.+/=-]{6,}"
    r"|\bbearer[ \t]+\S+"
    r"""|\b[\w-]{0,64}(?:token|api[_-]?key|secret|password)["']?[ \t]*[:=][ \t]*"""
    r"""(?P<value>"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;]+)""", re.I,
)


def _mask_value(match):
    raw = match.group("value")
    if raw is not None:
        value = raw.strip("\"'")
        if re.fullmatch(r"\d+(?:\.\d+)?[kKmM]?", value):
            return match[0]
        if not re.match(r"(?:sk-|ghp_|github_pat_|AIza|AKIA|eyJ)", value, re.I):
            if len(value) < 8 or (value.isalpha() and len(value) < 16 and value.islower()):
                return match[0]
    return "[REDACTED_SECRET]"


_HEADER = re.compile(r"\b((?:proxy-)?authorization|(?:set-)?cookie)[ \t]*:[^\r\n]*", re.I)


def redact(text):
    text = _HEADER.sub(r"\1: [REDACTED_SECRET]", text)
    for key, value in os.environ.items():
        if value and len(value) >= 6 and _SECRET_ENV.search(key) and not key.upper().startswith("GIT_"):
            text = text.replace(value, "[REDACTED_SECRET]")
    return config.redact_secrets(_SECRET_VALUE.sub(_mask_value, text))


def _stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        time.sleep(0.2)
        # Reap an exited leader first. On macOS, signaling a group containing
        # only its zombie can fail with EPERM instead of ESRCH. Still signal
        # the group in case a descendant ignored SIGTERM.
        proc.poll()
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _collect(proc, timeout, output):
    # Drain even after the cap, so noisy checks neither block nor fill the disk.
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as poll:
        poll.register(proc.stdout, selectors.EVENT_READ)
        while time.monotonic() < deadline:
            if not poll.select(min(0.2, deadline - time.monotonic())):
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                return proc.wait(timeout=max(0, deadline - time.monotonic()))
            output.extend(chunk[:VERIFY_LOG_LIMIT + 1 - len(output)])
    raise subprocess.TimeoutExpired(proc.args, timeout)


def execute(cwd: Path, cmd: str, timeout_sec: float, log_path: Path, *, started=None) -> dict:
    env = {k: v for k, v in config.sanitize_env_for_verify().items() if not _SECRET_ENV.search(k)}
    output = bytearray()
    try:
        argv = shlex.split(cmd)
        if not argv or timeout_sec <= 0:
            raise ValueError("Invalid verification configuration")
        with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              start_new_session=True) as proc:
            try:
                if started:
                    started(proc.pid)
                code = _collect(proc, timeout_sec, output)
                outcome = "pass" if code == 0 else "env_error" if code in (126, 127) else "test_failed"
            except subprocess.TimeoutExpired:
                _stop_group(proc)
                code, outcome = -1, "timeout"
            except BaseException:
                _stop_group(proc)
                raise
    except (OSError, ValueError) as exc:
        output.extend(f"Verification command error ({type(exc).__name__})\n".encode())
        code, outcome = None, "env_error"
    data = redact(output.decode(errors="replace")).encode()
    if max(len(output), len(data)) > VERIFY_LOG_LIMIT:
        marker = b"\n[... output truncated at 256 KiB ...]\n"
        data = data[:VERIFY_LOG_LIMIT - len(marker)].decode(errors="ignore").encode() + marker
    log_path.write_bytes(data)
    return dict(outcome=outcome, exit_code=code)
