"""Schedule tiny, isolated requests through installed AI coding CLIs."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PROMPT = "In one sentence, what is the capital of France?"
TIMEOUT_SECONDS = 60
RETRY_SECONDS = 60  # a failed ping is retried every minute until it succeeds or the night cutoff arrives
TICK_SECONDS = 20
REASON_LIMIT = 150
WINDOW = timedelta(hours=5)  # length of a subscription usage window
RESET_DELAY = timedelta(minutes=1)  # ping this long after a window's reset
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_TIMEOUT_SECONDS = 20
SESSION_LOOKBACK = timedelta(hours=36)
WINDOW_SOURCES = ("auto", "usage", "local-sessions", "off")
VERIFY_EARLY_TOLERANCE = timedelta(minutes=60)  # a reset may be rounded down by up to an hour
VERIFY_LATE_TOLERANCE = timedelta(minutes=5)


@dataclass(frozen=True)
class Provider:
    name: str
    enabled: bool
    binary: str
    model: str
    effort: str = ""


@dataclass(frozen=True)
class Config:
    start_time: dtime
    gap_minutes: int
    pings_per_day: int
    timezone: str
    providers: tuple[Provider, ...]
    log_file: Path
    state_file: Path
    window_source: str = "auto"
    night_cutoff: dtime = dtime(2, 0)  # no ping starts from this time until start_time


def load_config(path: Path) -> Config:
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    start = dtime.fromisoformat(raw.get("start_time", "07:00"))
    gap = int(raw.get("gap_minutes", 302))
    count = int(raw.get("pings_per_day", 3))
    if gap < 1 or not 1 <= count <= 48:
        raise ValueError("gap_minutes must be positive and pings_per_day must be 1..48")
    zone = raw.get("timezone", "local")
    if zone != "local":
        try:
            ZoneInfo(zone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown timezone: {zone}") from exc
    providers = []
    for name, defaults in (("claude", ("claude", "", "")), ("codex", ("codex", "luna", "low"))):
        section = raw.get(name, {})
        providers.append(Provider(name, bool(section.get("enabled", True)), str(section.get("binary", defaults[0])),
                                  str(section.get("model", defaults[1])), str(section.get("effort", defaults[2]))))
    source = str(raw.get("window_source", "auto"))
    if source not in WINDOW_SOURCES:
        raise ValueError(f"window_source must be one of {', '.join(WINDOW_SOURCES)}")
    cutoff = dtime.fromisoformat(str(raw.get("night_cutoff", "02:00")))
    return Config(start, gap, count, zone, tuple(providers), Path(raw.get("log_file", "pinger.log")),
                  Path(raw.get("state_file", ".pinger-state.json")), source, cutoff)


def timezone_for(config: Config):
    if config.timezone != "local":
        return ZoneInfo(config.timezone)
    if os.environ.get("TZ"):
        try:
            return ZoneInfo(os.environ["TZ"])
        except ZoneInfoNotFoundError:
            pass
    try:
        with Path("/etc/localtime").open("rb") as stream:
            return ZoneInfo.from_file(stream, key="local")
    except OSError:
        return datetime.now().astimezone().tzinfo


def schedule_for(day: date, config: Config) -> list[datetime]:
    zone = timezone_for(config)
    start = datetime.combine(day, config.start_time, tzinfo=zone)
    return [start + timedelta(minutes=config.gap_minutes * i) for i in range(config.pings_per_day)]


def _seconds(value) -> int:
    return value.hour * 3600 + value.minute * 60 + value.second


def in_night(moment: datetime, config: Config) -> bool:
    """True from the night cutoff (default 02:00) until the day's start time (default 07:00), local time."""
    local = moment.astimezone(timezone_for(config))
    span = (_seconds(config.start_time) - _seconds(config.night_cutoff)) % 86400
    return (_seconds(local) - _seconds(config.night_cutoff)) % 86400 < span


def next_day_start(moment: datetime, config: Config) -> datetime:
    """First start_time strictly after `moment`."""
    today = moment.astimezone(timezone_for(config)).date()
    return min(s for off in (-1, 0, 1) for s in [schedule_for(today + timedelta(days=off), config)[0]] if s > moment)


def command_for(provider: Provider, workdir: Path) -> list[str]:
    if provider.name == "claude":
        # Model/effort are only passed when explicitly configured; otherwise the CLI defaults apply.
        extra = (["--model", provider.model] if provider.model else []) + (["--effort", provider.effort] if provider.effort else [])
        return [provider.binary, "--print", *extra, "--tools", "", "--no-session-persistence", PROMPT]
    if provider.name == "codex":
        return [provider.binary, "exec", "--ephemeral", "--ignore-user-config", "--model", provider.model,
                "-c", f'model_reasoning_effort="{provider.effort}"', "--sandbox", "read-only", "--cd", str(workdir), PROMPT]
    raise ValueError(f"unsupported provider: {provider.name}")


_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:authorization|bearer|token|api[_-]?key|secret|password|passwd|credential)s?\b\s*[:=]?\s*\S+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b(?:gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bey[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.?[A-Za-z0-9_-]*"),
    re.compile(r"\b(?=[A-Za-z0-9_+/=-]*\d)[A-Za-z0-9_+/=-]{24,}"),
)


def sanitize_reason(text: str, limit: int = REASON_LIMIT) -> str:
    """One short line of CLI output with anything token/key-shaped redacted."""
    text = " ".join(text[:4000].split())
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text[:limit]


def _now() -> datetime:
    return datetime.now().astimezone()


def run_one(provider: Provider, log: logging.Logger) -> bool:
    stamp = _now().isoformat(timespec="seconds")
    head = f"{stamp} {provider.name} model={provider.model or 'default'}"
    if not shutil.which(provider.binary):
        log.info("%s fail CLI not found", head)
        return False
    try:
        with tempfile.TemporaryDirectory(prefix="pinger-") as tempdir:
            env = os.environ.copy()
            # Claude's bare mode demands API-key auth; the ping must use the CLI's normal login.
            env.pop("CLAUDE_CODE_SIMPLE", None)
            result = subprocess.run(command_for(provider, Path(tempdir)), cwd=tempdir, env=env,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                                    timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        log.info("%s fail timed out after %ss", head, TIMEOUT_SECONDS)
        return False
    except OSError:
        log.info("%s fail could not start CLI", head)
        return False
    except Exception as exc:  # one provider's surprise must never escape
        log.info("%s fail unexpected %s", head, type(exc).__name__)
        return False
    if result.returncode != 0:
        reason = sanitize_reason(f"{result.stderr or ''} {result.stdout or ''}")
        log.info("%s fail exit %s%s", head, result.returncode, f": {reason}" if reason else "")
        return False
    log.info("%s ok", head)
    return True


def make_logger(path: Path) -> logging.Logger:
    logger = logging.getLogger("pinger")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    logger.addHandler(stream)
    path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    return logger


def perform_provider(provider: Provider, logger: logging.Logger, sleep=time.sleep, clock=_now,
                     allowed=lambda moment: True) -> datetime | None:
    """Ping until it succeeds, retrying every RETRY_SECONDS; give up only when `allowed(now)` turns false (night cutoff).

    The first attempt always runs (the caller decided it is due); every retry first checks `allowed`.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            if run_one(provider, logger):
                return clock()
        except Exception as exc:
            logger.info("%s %s unexpected %s", _now().isoformat(timespec="seconds"), provider.name, type(exc).__name__)
        sleep(RETRY_SECONDS)
        if not allowed(clock()):
            logger.info("%s %s dropped after %s attempts: night cutoff", clock().isoformat(timespec="seconds"),
                        provider.name, attempt)
            return None


def perform(providers: tuple[Provider, ...], logger: logging.Logger, sleep=time.sleep, clock=_now,
            allowed=lambda moment: True) -> dict[str, datetime]:
    """Ping every enabled provider; returns {provider name: success time} for the ones that worked."""
    # Each provider retries on its own thread so a failing one never delays another.
    results: dict[str, datetime] = {}

    def work(provider: Provider) -> None:
        done = perform_provider(provider, logger, sleep, clock, allowed)
        if done is not None:
            results[provider.name] = done

    threads = [threading.Thread(target=work, args=(p,), daemon=True) for p in providers if p.enabled]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


# State file: {"last_success": iso, "providers": {name: {"last_success": iso, "last_attempt": iso}}}.
# "last_attempt" is written before a round starts, so a restart mid-round skips to the next due ping.
def _parse_time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}  # the old list-of-slots format is ignored


def provider_times(state: dict, name: str) -> tuple[datetime | None, datetime | None]:
    entry = state.get("providers", {}).get(name, {}) if isinstance(state.get("providers"), dict) else {}
    if not isinstance(entry, dict):
        return None, None
    return _parse_time(entry.get("last_success")), _parse_time(entry.get("last_attempt"))


def mark(state: dict, name: str, key: str, when: datetime) -> None:
    providers = state.setdefault("providers", {})
    providers.setdefault(name, {})[key] = when.isoformat(timespec="seconds")
    successes = [e["last_success"] for e in providers.values() if isinstance(e, dict) and e.get("last_success")]
    if successes:
        state["last_success"] = max(successes, key=lambda v: _parse_time(v) or datetime.min.replace(tzinfo=ZoneInfo("UTC")))


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# ---- real 5-hour window (reset time) ----
# Other Claude use on the same subscription (agents, phone) opens windows the fixed schedule cannot see, so the
# reset time is read first from the usage endpoint the Claude Code CLI itself uses, then from local session
# timestamps. Tokens are read locally, sent only to USAGE_URL and never logged or stored.

@dataclass(frozen=True)
class WindowReading:
    source: str  # "usage", "local-sessions" or "none" (nothing could be read)
    reset: datetime | None = None  # end of the open window; None = no open window (or unknown when source is "none")
    note: str = ""  # short, secret-free remark, e.g. why a better source was unavailable


class WindowUnavailable(Exception):
    """A window source could not be read; the message is short and never contains secrets."""


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def read_usage_reset(now: datetime, credentials: Path | None = None, opener=urllib.request.urlopen) -> datetime | None:
    """five_hour.resets_at from the usage endpoint, or None when no window is open."""
    credentials = credentials or claude_dir() / ".credentials.json"
    try:
        oauth = json.loads(credentials.read_text(encoding="utf-8"))["claudeAiOauth"]
        token, expires = oauth["accessToken"], oauth.get("expiresAt")
        if not isinstance(token, str) or not token:
            raise KeyError("accessToken")
    except OSError:
        raise WindowUnavailable("no local CLI credentials") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise WindowUnavailable("unrecognised credentials file") from None
    if isinstance(expires, (int, float)) and expires / 1000 <= now.timestamp() + 30:
        raise WindowUnavailable("access token expired (the CLI renews it on its next use)")
    request = urllib.request.Request(USAGE_URL, headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                                          "anthropic-beta": "oauth-2025-04-20", "User-Agent": "5h-pinger"})
    try:
        with opener(request, timeout=USAGE_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read(1_000_000))
    except urllib.error.HTTPError as exc:
        raise WindowUnavailable(f"usage endpoint HTTP {exc.code}") from None
    except (OSError, ValueError) as exc:
        raise WindowUnavailable(f"usage endpoint unreachable ({type(exc).__name__})") from None
    if not isinstance(data, dict) or "five_hour" not in data or not isinstance(data["five_hour"], (dict, type(None))):
        raise WindowUnavailable("unexpected usage response format")
    raw = (data["five_hour"] or {}).get("resets_at")
    if raw is None:
        return None
    reset = _parse_time(raw)
    if reset is None:
        raise WindowUnavailable("unexpected resets_at format")
    return reset if reset > now else None


def session_events(projects: Path, now: datetime, lookback: timedelta = SESSION_LOOKBACK) -> list[datetime]:
    """Activity times of local Claude Code sessions; only timestamps are extracted, never message content."""
    cutoff, events = now - lookback, []
    for path in projects.rglob("*.jsonl"):
        try:
            modified = datetime.fromtimestamp(path.stat().st_mtime, tz=now.tzinfo)
            if modified < cutoff:
                continue
            found = False
            with path.open("rb") as stream:
                for line in stream:
                    if b'"timestamp"' not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    stamp = _parse_time(record.get("timestamp")) if isinstance(record, dict) else None
                    if stamp is not None:
                        found = True
                        events.append(stamp)
            if not found:
                events.append(modified)
        except OSError:
            continue
    return [t for t in events if cutoff <= t <= now + timedelta(minutes=1)]


def window_from_events(events, now: datetime) -> datetime | None:
    """End of the window open at `now`: the first activity after the previous window ended starts a window."""
    start = None
    for moment in sorted(events):
        if moment > now:
            break
        if start is None or moment >= start + WINDOW:
            start = moment
    return start + WINDOW if start is not None and start + WINDOW > now else None


def read_window(config: Config, now: datetime, extra_events=(), credentials: Path | None = None,
                projects: Path | None = None, opener=urllib.request.urlopen) -> WindowReading:
    """Current window reset time for the Claude subscription, trying the usage endpoint, then local sessions.

    `extra_events` are the pinger's own successful pings: they open windows but leave no session record.
    """
    mode, note = config.window_source, ""
    if mode in ("auto", "usage"):
        try:
            return WindowReading("usage", read_usage_reset(now, credentials, opener))
        except WindowUnavailable as exc:
            note = f"usage unavailable: {exc}"
        except Exception as exc:  # a surprise here must never stop the schedule
            note = f"usage unavailable: {type(exc).__name__}"
    if mode in ("auto", "local-sessions"):
        try:
            events = session_events(projects or claude_dir() / "projects", now) + [t for t in extra_events if t <= now]
            return WindowReading("local-sessions", window_from_events(events, now), note)
        except Exception as exc:
            note = f"{note}; local sessions unavailable: {type(exc).__name__}".lstrip("; ")
    return WindowReading("none", None, note)


class WindowTracker:
    """Reads and logs the Claude window; a reading with a future reset is reused until the reset has passed."""

    def __init__(self, config: Config, logger: logging.Logger, reader=None):
        self.config, self.logger, self.reader, self.cached = config, logger, reader, None

    def applies(self, name: str) -> bool:
        return name == "claude" and self.config.window_source != "off"

    def read(self, now: datetime, state: dict, fresh: bool = False) -> WindowReading:
        if not fresh and self.cached is not None and self.cached.reset is not None and now < self.cached.reset + RESET_DELAY:
            return self.cached
        success, _ = provider_times(state, "claude")
        reader = self.reader or read_window
        try:
            reading = reader(self.config, now, [success] if success else [])
        except Exception as exc:
            reading = WindowReading("none", None, f"reader failed: {type(exc).__name__}")
        zone = timezone_for(self.config)
        if reading.reset is not None and reading.reset > now:
            what = f"window resets at {reading.reset.astimezone(zone):%H:%M}"
        elif reading.source == "none":
            what = "window unknown, using the fixed schedule"
        else:
            what = "no open window"
        self.logger.info("%s claude reset source=%s: %s%s", now.isoformat(timespec="seconds"), reading.source, what,
                         f" ({reading.note})" if reading.note else "")
        self.cached = reading if reading.reset is not None and reading.reset > now else None
        return reading

    def verify_ping(self, ping_time: datetime, now: datetime, state: dict) -> None:
        """After a successful ping, re-read the reset time to prove the ping opened a window."""
        self.cached = None
        reading = self.read(now, state, fresh=True)
        zone = timezone_for(self.config)
        if reading.source == "none":
            self.logger.info("%s claude could not confirm the new window (reset source none)", now.isoformat(timespec="seconds"))
        elif reading.reset is None or reading.reset <= now:
            self.logger.warning("%s claude warning: no open window after the ping (source %s)", now.isoformat(timespec="seconds"), reading.source)
        else:
            self.logger.info("%s claude window resets at %s (source %s)", now.isoformat(timespec="seconds"),
                             f"{reading.reset.astimezone(zone):%H:%M}", reading.source)
            expected = ping_time + WINDOW
            if not expected - VERIFY_EARLY_TOLERANCE <= reading.reset <= expected + VERIFY_LATE_TOLERANCE:
                self.logger.warning("%s claude warning: window reset %s is not about ping+5h (%s); the ping may not have opened a window",
                                    now.isoformat(timespec="seconds"), f"{reading.reset.astimezone(zone):%H:%M}",
                                    f"{expected.astimezone(zone):%H:%M}")


def next_ping(now: datetime, config: Config, last_success: datetime | None = None,
              last_attempt: datetime | None = None, window_reset: datetime | None = None) -> datetime | None:
    """When the next ping is planned (a time <= now means due immediately).

    The next ping is max(next slot, last successful ping + gap); the next slot is the first one after the last
    success or attempt. If a window opened by other use is still open then (`window_reset`), the ping waits until
    RESET_DELAY after its reset. A ping that would start between the night cutoff and the start time is moved to the
    next start time.
    """
    gap = timedelta(minutes=config.gap_minutes)
    marks = [t for t in (last_success, last_attempt) if t is not None]
    ref = max(marks) if marks else None
    today = now.astimezone(timezone_for(config)).date()
    slots = sorted(s for off in (-1, 0, 1) for s in schedule_for(today + timedelta(days=off), config))
    later = [s for s in slots if ref is None or s > ref]
    if not later:
        return None
    target = later[0] if last_success is None else max(later[0], last_success + gap)
    if window_reset is not None and window_reset + RESET_DELAY > max(target, now):
        target = window_reset + RESET_DELAY
    fire = max(target, now)
    if in_night(fire, config):
        target = next_day_start(fire, config)
    return target


def projected_pings(now: datetime, config: Config, last_success: datetime | None,
                    last_attempt: datetime | None = None, window_reset: datetime | None = None) -> list[tuple[datetime, bool]]:
    """Today's remaining pings as (time, due_now), assuming each succeeds on time."""
    today = now.astimezone(timezone_for(config)).date()
    planned, cursor, success, attempt = [], now, last_success, last_attempt
    for _ in range(100):
        target = next_ping(cursor, config, success, attempt, window_reset)
        if target is None:
            break
        fire = max(target, now)
        if fire.astimezone(timezone_for(config)).date() != today:
            break
        planned.append((fire, target <= now))
        cursor, success, attempt, window_reset = fire, fire, None, None
    return planned


def schedule_lines(config: Config, now: datetime, state: dict, window_reset: datetime | None = None) -> list[str]:
    """Today's plan; `window_reset` (the Claude window currently open) delays Claude's next ping."""
    zone = timezone_for(config)
    today = now.astimezone(zone).date()
    plans = {}
    for provider in config.providers:
        if not provider.enabled:
            continue
        success, attempt = provider_times(state, provider.name)
        lines = []
        if success and success.astimezone(zone).date() == today:
            lines.append(f"{success.astimezone(zone):%H:%M} (done)")
        lines += [f"{t.astimezone(zone):%H:%M}" + (" (due now)" if due else "") for t, due in projected_pings(
            now, config, success, attempt, window_reset if provider.name == "claude" else None)]
        plans[provider.name] = lines
    if not plans:
        plans[""] = [f"{t.astimezone(zone):%H:%M}" for t, _ in projected_pings(now, config, None)]
    if len({tuple(v) for v in plans.values()}) == 1:
        return next(iter(plans.values())) or ["(no more pings today)"]
    return [f"{name}: {line}" for name, lines in plans.items() for line in (lines or ["(no more pings today)"])]


def record_results(path: Path, results: dict[str, datetime]) -> None:
    if results:
        state = read_state(path)
        for name, when in results.items():
            mark(state, name, "last_success", when)
        write_state(path, state)


def scheduler(config: Config, logger: logging.Logger, clock=_now, sleep=time.sleep, reader=None) -> None:
    announced: dict[str, datetime | None] = {}
    windows = WindowTracker(config, logger, reader)
    logger.info("%s scheduler: window source setting %s", _now().isoformat(timespec="seconds"), config.window_source)
    while True:
        try:
            now = clock()
            state = read_state(config.state_file)
            due = []
            for provider in (p for p in config.providers if p.enabled):
                success, attempt = provider_times(state, provider.name)
                target = next_ping(now, config, success, attempt)
                if target is not None and target <= now and windows.applies(provider.name):
                    # A ping is due: never fire inside a window opened by other use; wait for its reset instead.
                    target = next_ping(now, config, success, attempt, windows.read(now, state).reset)
                if announced.get(provider.name, 0) != target:
                    announced[provider.name] = target
                    logger.info("%s scheduler: next ping %s at %s (last success %s)", now.isoformat(timespec="seconds"),
                                provider.name, target.isoformat(timespec="seconds") if target else "none",
                                success.isoformat(timespec="seconds") if success else "never")
                if target is not None and target <= now:
                    due.append(provider)
            if due:
                # Persist before running so a restart never duplicates a ping.
                for provider in due:
                    mark(state, provider.name, "last_attempt", now)
                write_state(config.state_file, state)
                results = perform(tuple(due), logger, sleep, clock, lambda moment: not in_night(moment, config))
                record_results(config.state_file, results)
                if "claude" in results and windows.applies("claude"):
                    windows.verify_ping(results["claude"], clock(), read_state(config.state_file))
        except Exception as exc:
            logger.info("%s scheduler error %s: %s", _now().isoformat(timespec="seconds"), type(exc).__name__, exc)
        sleep(TICK_SECONDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pinger")
    parser.add_argument("command", choices=("schedule", "ping-now", "run"))
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command == "schedule":
            now, state = _now(), read_state(config.state_file)
            reading = None
            if any(p.name == "claude" and p.enabled for p in config.providers) and config.window_source != "off":
                success, _ = provider_times(state, "claude")
                reading = read_window(config, now, [success] if success else [])
            print("\n".join(schedule_lines(config, now, state, reading.reset if reading else None)))
            if reading is not None:
                zone = timezone_for(config)
                print(f"claude window: {'resets at ' + format(reading.reset.astimezone(zone), '%H:%M') if reading.reset else 'none open or unknown'}"
                      f" (source {reading.source}{'; ' + reading.note if reading.note else ''})")
            return 0
        logger = make_logger(config.log_file)
        if args.command == "ping-now":
            results = perform(config.providers, logger, allowed=lambda moment: not in_night(moment, config))
            record_results(config.state_file, results)
            if "claude" in results and config.window_source != "off":
                WindowTracker(config, logger).verify_ping(results["claude"], _now(), read_state(config.state_file))
        else:
            scheduler(config, logger)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
