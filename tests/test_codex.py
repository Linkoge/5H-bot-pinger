"""Codex pings: ChatGPT login only, its own 5-hour window, independent of Claude."""
import json
import logging
import os
import sys
import threading
from datetime import datetime, time, timedelta

import pytest

import pinger

UTC = pinger.ZoneInfo("UTC")
NOW = datetime(2026, 1, 1, 9, tzinfo=UTC)


def config(tmp_path, *providers, **overrides):
    values = {"start_time": time(7), "gap_minutes": 302, "pings_per_day": 3, "timezone": "UTC",
              "providers": providers or (pinger.Provider("codex", True, "codex", "gpt-6-luna", "low"),),
              "log_file": tmp_path / "log", "state_file": tmp_path / "state"}
    values.update(overrides)
    return pinger.Config(**values)


def capture():
    lines = []

    class Handler(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    logger = logging.getLogger("codex-test")
    logger.handlers.clear()
    logger.addHandler(Handler())
    logger.setLevel(logging.INFO)
    return logger, lines


def fake_codex(tmp_path, login="Logged in using ChatGPT", reply=None):
    path = tmp_path / "codex"
    path.write_text(f"""#!{sys.executable}
import json, os, sys
with open({str(tmp_path / 'calls')!r}, "a") as out:
    out.write(json.dumps([sys.argv[1:], sorted(os.environ)]) + "\\n")
if sys.argv[1:3] == ["login", "status"]:
    print({login!r}, file=sys.stderr)
elif sys.argv[1] == "app-server":
    for line in sys.stdin:
        if json.loads(line).get("id") == 2:
            print(json.dumps({{"id": 2, "result": {reply!r}}}), flush=True)
""")
    path.chmod(0o755)
    return pinger.Provider("codex", True, str(path), "gpt-6-luna", "low")


def calls(tmp_path):
    return [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]


@pytest.mark.smoke
def test_codex_ping_never_sees_api_keys(tmp_path, monkeypatch):
    blocked = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_ACCESS_TOKEN", "AZURE_OPENAI_API_KEY")
    for name in blocked:
        monkeypatch.setenv(name, "x")
    logger, lines = capture()
    assert pinger.run_one(fake_codex(tmp_path), logger)
    assert lines[-1].endswith("codex model=gpt-6-luna ok")
    recorded = calls(tmp_path)
    assert [c[0][0] for c in recorded] == ["login", "exec"]
    assert "--skip-git-repo-check" in recorded[1][0]
    assert all(not set(blocked) & set(env) for _, env in recorded)


@pytest.mark.parametrize("status", ["Not logged in", "Logged in using an API key - sk-" + "a" * 20])
def test_codex_without_chatgpt_login_is_not_pinged(tmp_path, status):
    logger, lines = capture()
    assert not pinger.run_one(fake_codex(tmp_path, login=status), logger)
    assert "not logged in with ChatGPT" in lines[-1] and "a" * 20 not in lines[-1]
    assert [c[0][0] for c in calls(tmp_path)] == ["login"]


def limits(resets_in, used=5, minutes=300):
    return {"rateLimits": {"primary": {"usedPercent": used, "windowDurationMins": minutes,
                                       "resetsAt": int((NOW + resets_in).timestamp())}, "secondary": None}}


def test_codex_reset_from_app_server(tmp_path):
    provider = fake_codex(tmp_path, reply=limits(timedelta(hours=2)))
    assert pinger.codex_reset(pinger.query_codex_limits(provider.binary), NOW) == NOW + timedelta(hours=2)


def test_codex_reset_rules():
    full = timedelta(hours=5)
    assert pinger.codex_reset(limits(full, used=0), NOW) is None  # placeholder: nothing opened yet
    assert pinger.codex_reset(limits(full, used=0), NOW, own_recent=True) == NOW + full
    assert pinger.codex_reset(limits(timedelta(hours=-1)), NOW) is None
    with pytest.raises(pinger.WindowUnavailable):
        pinger.codex_reset(limits(full, minutes=10080), NOW)


def test_codex_window_falls_back_to_session_times(tmp_path, real_read_codex_window):
    def broken(binary):
        raise pinger.WindowUnavailable("offline")

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "a.jsonl").write_text(json.dumps({"timestamp": (NOW - timedelta(hours=1)).isoformat()}) + "\n")
    os.utime(sessions / "a.jsonl", (NOW.timestamp(), NOW.timestamp()))
    reading = real_read_codex_window(config(tmp_path), NOW, (), "codex", sessions, broken)
    assert (reading.source, reading.reset) == ("local-sessions", NOW + timedelta(hours=4))
    assert real_read_codex_window(config(tmp_path), NOW, (), "codex", tmp_path / "none", broken).source == "none"


class Stop(BaseException):
    pass


def test_codex_waits_for_its_own_window(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    current, pinged = [NOW], []
    ticks = iter([NOW + timedelta(hours=2, seconds=30), NOW + timedelta(hours=2, minutes=1)])

    def sleep(seconds):
        try:
            current[0] = next(ticks)
        except StopIteration:
            raise Stop from None

    monkeypatch.setattr(pinger, "run_one", lambda p, log: pinged.append(current[0]) or True)
    reader = lambda c, now, events: pinger.WindowReading("usage", NOW + timedelta(hours=2) if now < NOW + timedelta(hours=2) else None)
    with pytest.raises(Stop):
        pinger.scheduler(cfg, capture()[0], lambda: current[0], sleep, codex_reader=reader)
    assert pinged == [NOW + timedelta(hours=2, minutes=1)]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # how the test threads are stopped
def test_failing_codex_does_not_hold_up_claude(tmp_path, monkeypatch):
    cfg = config(tmp_path, pinger.Provider("claude", True, "claude", ""),
                 pinger.Provider("codex", True, "codex", "gpt-6-luna", "low"))
    current, claude_pings, done = [NOW], [], threading.Event()
    ticks = iter([NOW + timedelta(hours=5, minutes=2), NOW + timedelta(hours=5, minutes=3)])

    def sleep(seconds):
        if seconds == pinger.RETRY_SECONDS:  # codex is stuck retrying until claude has finished
            assert done.wait(10)
            raise SystemExit  # ends only the codex thread
        try:
            current[0] = next(ticks)
        except StopIteration:
            done.set()
            raise SystemExit from None

    def run_one(provider, log):
        if provider.name == "claude":
            claude_pings.append(current[0])
            return True
        return False

    monkeypatch.setattr(pinger, "run_one", run_one)
    pinger.scheduler(cfg, capture()[0], lambda: current[0], sleep)
    assert claude_pings == [NOW, NOW + timedelta(hours=5, minutes=2)]
