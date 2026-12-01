"""Window-aware scheduling: reset time from the usage endpoint or local session records, then ping after it."""
import io
import json
import logging
import os
import urllib.error
from datetime import datetime, time, timedelta

import pytest

import pinger

UTC = pinger.ZoneInfo("UTC")
FAKE_TOKEN = "tok-" + "x" * 30  # built at runtime; never a real credential


def at(hour, minute=0, second=0, day=1):
    return datetime(2026, 1, day, hour, minute, second, tzinfo=UTC)


def config(tmp_path, **overrides):
    values = {"start_time": time(7), "gap_minutes": 302, "pings_per_day": 3, "timezone": "UTC",
              "providers": (pinger.Provider("claude", True, "claude", ""),),
              "log_file": tmp_path / "log", "state_file": tmp_path / "state"}
    values.update(overrides)
    return pinger.Config(**values)


def hms(value):
    return value.strftime("%d %H:%M:%S")


def capture(name):
    records = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append((record.levelname, record.getMessage()))

    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.addHandler(Handler())
    logger.setLevel(logging.INFO)
    return logger, records


# ---- scheduling decisions (pure) ----

@pytest.mark.smoke
def test_open_window_at_start_defers_ping_to_just_after_reset(tmp_path):
    cfg = config(tmp_path)
    # an agent window runs until 08:38: the 07:00 ping would be wasted, so ping 1-2 minutes after the reset
    target = pinger.next_ping(at(7, 0, 5), cfg, None, None, at(8, 38))
    assert at(8, 39) <= target <= at(8, 40)
    assert target > at(8, 38) + timedelta(seconds=59)
    # and the 5h02m rhythm continues from that ping
    assert hms(pinger.next_ping(target, cfg, target)) == "01 13:41:30"


@pytest.mark.smoke
def test_no_open_window_pings_immediately(tmp_path):
    cfg = config(tmp_path)
    assert pinger.next_ping(at(7, 0, 5), cfg, None, None, None) <= at(7, 0, 5)
    assert pinger.next_ping(at(9, 30), cfg, None, None, None) <= at(9, 30)  # boot catch-up
    assert pinger.next_ping(at(9, 30), cfg, None, None, at(9, 0)) <= at(9, 30)  # stale reset in the past


def test_reset_before_future_slot_does_not_move_it(tmp_path):
    cfg = config(tmp_path)
    assert hms(pinger.next_ping(at(9, 0), cfg, at(7, 0), None, at(11, 0))) == "01 12:02:00"
    # a reset after the slot does
    assert hms(pinger.next_ping(at(9, 0), cfg, at(7, 0), None, at(13, 0))) == "01 13:01:30"


def test_reset_during_wait_window_is_still_held(tmp_path):
    cfg = config(tmp_path)
    # between the reset (08:38) and reset+delay the ping is not yet due
    assert pinger.next_ping(at(8, 38, 30), cfg, None, None, at(8, 38)) > at(8, 38, 30)
    assert pinger.next_ping(at(8, 39, 30), cfg, None, None, at(8, 38)) <= at(8, 39, 30)


def test_night_rule_with_windows(tmp_path):
    cfg = config(tmp_path)
    # reset after the active period ends (22:06): nothing tonight, resume at the next start
    assert hms(pinger.next_ping(at(20, 0), cfg, at(15, 0), None, at(23, 0))) == "02 07:00:00"
    # no ping whose window would still be open at the next day's 07:00 (4 pings: active period lasts until 03:08)
    four = config(tmp_path, pings_per_day=4)
    assert pinger.next_ping(at(2, 0, day=2), four, at(22, 6)) == at(7, 0, day=2)  # 03:08 + 5h would overlap 07:00
    assert pinger.next_ping(at(1, 0, day=2), four, at(22, 6)) == at(7, 0, day=2)


def test_schedule_lines_show_delayed_ping(tmp_path):
    cfg = config(tmp_path)
    assert pinger.schedule_lines(cfg, at(7, 1), {}, at(8, 38)) == ["08:39", "13:41", "18:43"]
    assert pinger.schedule_lines(cfg, at(7, 1), {}) == ["07:01 (due now)", "12:03", "17:05"]


# ---- usage source ----

class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def credentials(tmp_path, expires=None, token=FAKE_TOKEN):
    path = tmp_path / ".credentials.json"
    oauth = {"accessToken": token, "refreshToken": "refresh-" + "y" * 20,
             "expiresAt": int((expires or at(23, 0, day=2)).timestamp() * 1000)}
    path.write_text(json.dumps({"claudeAiOauth": oauth}))
    return path


def opener_for(payload, seen=None):
    def opener(request, timeout):
        if seen is not None:
            seen.append((request.full_url, dict(request.header_items()), timeout))
        if isinstance(payload, Exception):
            raise payload
        return FakeResponse(json.dumps(payload).encode())
    return opener


def test_usage_reads_five_hour_reset(tmp_path):
    seen = []
    payload = {"five_hour": {"utilization": 9.0, "resets_at": "2026-01-01T08:38:00.009854+00:00"}, "seven_day": {}}
    reset = pinger.read_usage_reset(at(7), credentials(tmp_path), opener_for(payload, seen))
    assert reset == datetime(2026, 1, 1, 8, 38, 0, 9854, tzinfo=UTC)
    url, headers, timeout = seen[0]
    assert url == pinger.USAGE_URL and timeout == pinger.USAGE_TIMEOUT_SECONDS
    assert headers["Authorization"] == f"Bearer {FAKE_TOKEN}"


def test_usage_no_open_window(tmp_path):
    creds = credentials(tmp_path)
    assert pinger.read_usage_reset(at(7), creds, opener_for({"five_hour": None})) is None
    assert pinger.read_usage_reset(at(7), creds, opener_for({"five_hour": {"utilization": 0, "resets_at": None}})) is None
    assert pinger.read_usage_reset(at(9), creds, opener_for({"five_hour": {"resets_at": "2026-01-01T08:38:00+00:00"}})) is None


@pytest.mark.parametrize("payload", [{"other": 1}, {"five_hour": "x"}, {"five_hour": {"resets_at": "garbage"}}, ["list"]])
def test_usage_unexpected_format_is_unavailable(tmp_path, payload):
    with pytest.raises(pinger.WindowUnavailable):
        pinger.read_usage_reset(at(7), credentials(tmp_path), opener_for(payload))


def test_usage_failures_are_unavailable_and_secret_free(tmp_path):
    creds = credentials(tmp_path)
    errors = [urllib.error.HTTPError(pinger.USAGE_URL, 401, f"bad {FAKE_TOKEN}", {}, None), OSError(f"down {FAKE_TOKEN}"),
              TimeoutError(FAKE_TOKEN)]
    for error in errors:
        with pytest.raises(pinger.WindowUnavailable) as caught:
            pinger.read_usage_reset(at(7), creds, opener_for(error))
        assert FAKE_TOKEN not in str(caught.value)
    with pytest.raises(pinger.WindowUnavailable, match="no local CLI credentials"):
        pinger.read_usage_reset(at(7), tmp_path / "missing.json", opener_for({}))
    (tmp_path / "bad.json").write_text("{not json")
    with pytest.raises(pinger.WindowUnavailable):
        pinger.read_usage_reset(at(7), tmp_path / "bad.json", opener_for({}))


def test_usage_expired_token_makes_no_request(tmp_path):
    seen = []
    creds = credentials(tmp_path, expires=at(6, 0))
    with pytest.raises(pinger.WindowUnavailable, match="expired"):
        pinger.read_usage_reset(at(7), creds, opener_for({"five_hour": None}, seen))
    assert seen == []


# ---- local-sessions source ----

def session_file(root, name, stamps, secret="SECRET-PROMPT-TEXT"):
    path = root / "proj" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "user", "timestamp": s.isoformat().replace("+00:00", "Z"), "message": {"content": secret}})
             for s in stamps]
    path.write_text("\n".join(lines + ["not json " + secret]) + "\n")
    return path


def test_window_from_events_chain():
    # agent activity from 03:38 opens a window to 08:38; the next activity after it starts another
    events = [at(3, 38), at(5, 0), at(8, 0), at(8, 40)]
    assert pinger.window_from_events(events, at(7, 0)) == at(8, 38)
    assert pinger.window_from_events(events, at(8, 41)) == at(13, 40)
    assert pinger.window_from_events(events, at(13, 41)) is None
    assert pinger.window_from_events([], at(7)) is None


def test_session_events_read_timestamps_only(tmp_path):
    projects = tmp_path / "projects"
    session_file(projects, "a", [at(3, 38), at(5, 0)])
    session_file(projects, "b", [at(1, 0, day=1) - timedelta(days=3)])  # outside the lookback
    old = session_file(projects, "c", [at(2, 0, day=1) - timedelta(days=3)])
    os.utime(old, (at(1).timestamp() - 5 * 86400,) * 2)
    events = pinger.session_events(projects, at(7))
    assert events == [at(3, 38), at(5, 0)]
    assert all(isinstance(e, datetime) for e in events)


def test_session_events_file_without_timestamps_uses_mtime(tmp_path):
    projects = tmp_path / "projects"
    path = projects / "p" / "x.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("{}\n")
    os.utime(path, (at(4).timestamp(),) * 2)
    assert pinger.session_events(projects, at(7)) == [at(4)]


def test_read_window_auto_falls_back_to_local_sessions(tmp_path, real_read_window):
    projects = tmp_path / "projects"
    session_file(projects, "a", [at(3, 38)])
    reading = real_read_window(config(tmp_path), at(7), (), credentials(tmp_path), projects, opener_for(OSError("offline")))
    assert reading.source == "local-sessions" and reading.reset == at(8, 38)
    assert "usage unavailable" in reading.note and FAKE_TOKEN not in reading.note


def test_read_window_prefers_usage(tmp_path, real_read_window):
    projects = tmp_path / "projects"
    session_file(projects, "a", [at(3, 38)])
    payload = {"five_hour": {"resets_at": "2026-01-01T09:00:00+00:00"}}
    reading = real_read_window(config(tmp_path), at(7), (), credentials(tmp_path), projects, opener_for(payload))
    assert (reading.source, reading.reset) == ("usage", at(9, 0))


def test_read_window_none_when_nothing_readable(tmp_path, real_read_window):
    reading = real_read_window(config(tmp_path), at(7), (), tmp_path / "missing", tmp_path / "no-projects", opener_for({}))
    # an empty/missing projects directory is a readable source with no activity: no open window
    assert reading.source == "local-sessions" and reading.reset is None


def test_read_window_modes(tmp_path, real_read_window):
    projects = tmp_path / "projects"
    session_file(projects, "a", [at(3, 38)])
    creds, failing = credentials(tmp_path), opener_for(OSError("offline"))
    only_usage = real_read_window(config(tmp_path, window_source="usage"), at(7), (), creds, projects, failing)
    assert only_usage.source == "none" and only_usage.reset is None and "usage unavailable" in only_usage.note
    only_local = real_read_window(config(tmp_path, window_source="local-sessions"), at(7), (), creds, projects, failing)
    assert (only_local.source, only_local.reset) == ("local-sessions", at(8, 38))
    off = real_read_window(config(tmp_path, window_source="off"), at(7), (), creds, projects, opener_for({}))
    assert off.source == "none"


def test_local_sessions_include_the_pingers_own_successes(tmp_path, real_read_window):
    # pings use --no-session-persistence, so they leave no record; the last success must still count
    projects = tmp_path / "projects"
    session_file(projects, "a", [at(3, 38)])
    reading = real_read_window(config(tmp_path, window_source="local-sessions"), at(9, 0), [at(8, 39)], None, projects)
    assert reading.reset == at(13, 39)


def test_config_window_source(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('timezone="UTC"\n')
    assert pinger.load_config(path).window_source == "auto"
    path.write_text('timezone="UTC"\nwindow_source="local-sessions"\n')
    assert pinger.load_config(path).window_source == "local-sessions"
    path.write_text('timezone="UTC"\nwindow_source="bogus"\n')
    with pytest.raises(ValueError):
        pinger.load_config(path)


# ---- scheduler integration with a fake reader ----

class Stop(Exception):
    pass


def run_scheduler(cfg, ticks, monkeypatch, reader, logger=None):
    """Run the loop through the tick times; returns the list of real ping times."""
    pings, times, current = [], iter(ticks), [None]

    def fake_run_one(provider, log):
        pings.append(current[0])
        return True

    monkeypatch.setattr(pinger, "run_one", fake_run_one)

    def sleep(seconds):
        if seconds != pinger.TICK_SECONDS:
            return
        try:
            current[0] = next(times)
        except StopIteration:
            raise Stop from None

    current[0] = next(times)
    logger = logger or capture("sched-quiet")[0]
    with pytest.raises(Stop):
        pinger.scheduler(cfg, logger, lambda: current[0], sleep, reader)
    return pings


def fixed_reader(reading, calls=None):
    def reader(config, now, events):
        if calls is not None:
            calls.append(now)
        return reading
    return reader


@pytest.mark.smoke
def test_scheduler_waits_for_open_window_then_pings(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    logger, records = capture("sched-open")
    calls = []
    reading = pinger.WindowReading("usage", at(8, 38))
    ticks = [at(7, 0), at(7, 0, 20), at(8, 0), at(8, 38, 10), at(8, 39, 10), at(8, 39, 40), at(8, 40), at(9, 0)]
    # after the ping the reader reports the new window (ping + 5h)
    def reader(config, now, events):
        calls.append(now)
        return pinger.WindowReading("usage", at(13, 39)) if events else reading

    pings = run_scheduler(cfg, ticks, monkeypatch, reader, logger)
    assert pings == [at(8, 39, 40)]  # first tick after 08:38 + 90 s; never at 07:00
    messages = [m for _, m in records]
    assert any("source=usage" in m and "window resets at 08:38" in m for m in messages)
    assert any("claude window resets at 13:39 (source usage)" in m for m in messages)
    assert not [lvl for lvl, _ in records if lvl == "WARNING"]
    assert len([c for c in calls if c < at(8, 39)]) == 1  # the open window's reading is reused, not polled every tick
    saved = json.loads(cfg.state_file.read_text())
    assert saved["providers"]["claude"]["last_success"].startswith("2026-01-01T08:39:40")


@pytest.mark.smoke
def test_scheduler_pings_now_without_open_window(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    logger, records = capture("sched-none")
    reader = fixed_reader(pinger.WindowReading("usage", None))
    pings = run_scheduler(cfg, [at(7, 0), at(7, 0, 20)], monkeypatch, reader, logger)
    assert pings == [at(7, 0)]
    assert any("source=usage" in m and "no open window" in m for _, m in records)


def test_scheduler_boot_catch_up_respects_open_window(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    reader = fixed_reader(pinger.WindowReading("local-sessions", at(11, 0)))
    pings = run_scheduler(cfg, [at(9, 30), at(9, 31), at(10, 0)], monkeypatch, reader)
    assert pings == []  # boot inside someone else's window: wait
    pings = run_scheduler(cfg, [at(9, 30), at(9, 31)], monkeypatch, fixed_reader(pinger.WindowReading("usage", None)))
    assert pings == [at(9, 30)]


def test_scheduler_unavailable_source_keeps_fixed_behaviour(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    logger, records = capture("sched-unavail")
    reader = fixed_reader(pinger.WindowReading("none", None, "usage unavailable: no local CLI credentials"))
    pings = run_scheduler(cfg, [at(7, 0), at(7, 1)], monkeypatch, reader, logger)
    assert pings == [at(7, 0)]
    messages = [m for _, m in records]
    assert any("source=none" in m and "fixed schedule" in m for m in messages)
    assert any("could not confirm" in m for m in messages)


def test_scheduler_reader_crash_keeps_fixed_behaviour(tmp_path, monkeypatch):
    cfg = config(tmp_path)

    def reader(config, now, events):
        raise RuntimeError("boom")

    assert run_scheduler(cfg, [at(7, 0), at(7, 1)], monkeypatch, reader) == [at(7, 0)]


def test_scheduler_warns_when_reset_did_not_move(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    logger, records = capture("sched-warn")
    # the reset stays 08:00 after the ping at 07:00 instead of moving to ~12:00
    reader = lambda config, now, events: pinger.WindowReading("usage", None if not events else at(8, 0))
    run_scheduler(cfg, [at(7, 0), at(7, 1)], monkeypatch, reader, logger)
    warnings = [m for lvl, m in records if lvl == "WARNING"]
    assert len(warnings) == 1 and "not about ping+5h" in warnings[0]
    assert any("claude window resets at 08:00 (source usage)" in m for _, m in records)


def test_scheduler_warns_when_no_window_opened(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    logger, records = capture("sched-warn2")
    run_scheduler(cfg, [at(7, 0), at(7, 1)], monkeypatch, fixed_reader(pinger.WindowReading("usage", None)), logger)
    assert any(lvl == "WARNING" and "no open window after the ping" in m for lvl, m in records)


def test_window_source_off_never_reads(tmp_path, monkeypatch):
    cfg = config(tmp_path, window_source="off")
    calls = []
    pings = run_scheduler(cfg, [at(9, 30), at(9, 31)], monkeypatch, fixed_reader(pinger.WindowReading("usage", at(11)), calls))
    assert pings == [at(9, 30)] and calls == []


def test_window_after_wait_is_reread_and_can_move(tmp_path, monkeypatch):
    # someone opened a new window right after the old one reset: keep waiting, never ping inside it
    cfg = config(tmp_path)
    readings = iter([pinger.WindowReading("usage", at(8, 38)), pinger.WindowReading("usage", at(13, 40))])
    reader = lambda config, now, events: next(readings)
    pings = run_scheduler(cfg, [at(7, 0), at(8, 39, 40), at(8, 41), at(12, 0)], monkeypatch, reader)
    assert pings == []


def test_ping_now_logs_window(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(f'timezone="UTC"\nstate_file="{tmp_path / "s.json"}"\nlog_file="{tmp_path / "x.log"}"\n'
                        '[claude]\nenabled=true\n[codex]\nenabled=false\n')
    monkeypatch.setattr(pinger, "run_one", lambda provider, log: True)
    monkeypatch.setattr(pinger, "read_window", lambda config, now, extra=(), **kw: pinger.WindowReading("usage", now + timedelta(hours=5)))
    assert pinger.main(["ping-now", "--config", str(cfg_file)]) == 0
    log = (tmp_path / "x.log").read_text()
    assert "claude window resets at" in log and "source usage" in log and "warning" not in log


def test_schedule_command_shows_window_source(tmp_path, monkeypatch, capsys):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(f'timezone="UTC"\nstate_file="{tmp_path / "s.json"}"\n[claude]\nenabled=true\n[codex]\nenabled=false\n')
    reset = pinger._now() + timedelta(hours=2)
    monkeypatch.setattr(pinger, "read_window", lambda config, now, extra=(), **kw: pinger.WindowReading("usage", reset))
    assert pinger.main(["schedule", "--config", str(cfg_file)]) == 0
    assert "claude window: resets at" in capsys.readouterr().out
