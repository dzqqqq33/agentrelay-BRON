"""Process-group cleanup when a verification or post-land sync times out."""
import signal
from unittest.mock import Mock

import pytest

from agent_relay import verification


@pytest.mark.parametrize("descendant_alive", [False, True])
def test_reap_leader_before_escalation(monkeypatch, descendant_alive):
    proc = Mock(pid=1234)
    proc.poll.return_value = -signal.SIGTERM
    signals = []

    def killpg(pid, sig):
        assert pid == proc.pid
        signals.append(sig)
        if sig == signal.SIGKILL:
            if not proc.poll.called:
                raise PermissionError("macOS zombie-only group")
            if not descendant_alive:
                raise ProcessLookupError

    monkeypatch.setattr(verification.os, "killpg", killpg)
    monkeypatch.setattr(verification.time, "sleep", lambda _: None)
    verification._stop_group(proc)
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    proc.wait.assert_called_once_with()


def test_real_permission_failure_is_not_suppressed(monkeypatch):
    proc = Mock(pid=1234)
    proc.poll.return_value = None
    monkeypatch.setattr(verification.os, "killpg", Mock(side_effect=[None, PermissionError()]))
    monkeypatch.setattr(verification.time, "sleep", lambda _: None)
    with pytest.raises(PermissionError):
        verification._stop_group(proc)
