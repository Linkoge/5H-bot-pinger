import pytest

import pinger

REAL_READ_WINDOW = pinger.read_window


@pytest.fixture(autouse=True)
def _no_real_window_source(monkeypatch, tmp_path):
    """Tests never touch the real Claude login, session records or network; window tests inject fakes."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))
    monkeypatch.setattr(pinger, "read_window", lambda config, now, extra_events=(), **kw: pinger.WindowReading("none"))


@pytest.fixture
def real_read_window():
    return REAL_READ_WINDOW
