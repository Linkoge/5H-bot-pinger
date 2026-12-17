import pytest

import pinger

REAL_READ_WINDOW = pinger.read_window
REAL_READ_CODEX_WINDOW = pinger.read_codex_window


@pytest.fixture(autouse=True)
def _no_real_window_source(monkeypatch, tmp_path):
    """Tests never touch the real Claude login, session records or network; window tests inject fakes."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-home"))
    monkeypatch.setattr(pinger, "read_codex_window", lambda config, now, extra_events=(), *a, **kw: pinger.WindowReading("none"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))
    monkeypatch.setattr(pinger, "read_window", lambda config, now, extra_events=(), **kw: pinger.WindowReading("none"))


@pytest.fixture
def real_read_window():
    return REAL_READ_WINDOW


@pytest.fixture
def real_read_codex_window():
    return REAL_READ_CODEX_WINDOW
