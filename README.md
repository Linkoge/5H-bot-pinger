# 5H-bot-pinger

## What it is

`pinger` is a small Python tool that makes scheduled, tiny requests through your installed Claude Code and Codex command line tools. It can help start a subscription usage window near the times you choose.

Claude and Codex subscriptions limit usage over rolling five-hour windows. The window begins with the first request after the prior window has ended; while you are idle, its timer does not count down. For example, if a window ends at 14:00 and you next use the AI at 20:00, that next window starts at 20:00. If you use it up, the following wait can be another five hours.

Without scheduled pings, first use at 11:00 could start a window that runs out before the next useful session, leaving a wait until about 16:00. With pings at 07:00, 12:02, and 17:04, a session beginning at 11:00 can get a fresh window around 12:02 instead. Provider behavior and limits can vary, so this is an approximation, not a guaranteed reset time.

## How it works

Set one daily start time, a gap (302 minutes by default: five hours plus a two-minute safety margin), and a number of pings. The example configuration creates 07:00, 12:02, and 17:04 each day. The timezone can be `local` or an IANA timezone name.

Each enabled provider gets one non-interactive request with the short, ordinary question prompt (`In one sentence, what is the capital of France?`). Claude uses the CLI's default model and effort: `--model`/`--effort` are passed only if `model`/`effort` are set in the `[claude]` config section (empty or absent means CLI default). Tiny Haiku/low-effort "reply ok" pings were answered but did not start the subscription 5-hour usage window, so the default now looks like ordinary usage. `deploy.sh` removes the old `model = "haiku"`/`effort = "low"` lines from an existing live Claude config, preserving other settings. Claude runs with an empty temporary working directory, no tools, and no saved session. Codex defaults to model `gpt-6-luna` (the smallest current model offered to a ChatGPT login; the bare name `luna` is rejected) and lowest reasoning effort (`low`), with a temporary working directory, read-only sandbox, and ephemeral session. Codex pings are billed to the ChatGPT subscription only: `OPENAI_*`, `CODEX_API_KEY`, `CODEX_ACCESS_TOKEN` and `AZURE_OPENAI_API_KEY` are removed from the CLI's environment, and a ping is sent only if `codex login status` says `Logged in using ChatGPT` (an API-key login or no login is logged as a failure with the reason). Claude and Codex are scheduled independently, each on its own thread with the same start time, gap, retries, night cutoff and catch-up, so a missing or logged-out `codex` never delays Claude. No project instructions such as `CLAUDE.md` or `AGENTS.md` are present in the temporary directory. The ping uses the CLI's own existing login (a subscription login works; `CLAUDE_CODE_SIMPLE`/bare mode, which requires an API key, is never set). Successful output is discarded. On failure only a short single-line reason is logged: the exit code plus the first 150 characters of the CLI's stderr/stdout (for example `fail exit 1: Not logged in` or a usage-limit message), with anything token- or key-shaped redacted.

Each attempt has a 60-second timeout. A failed ping (network down, CLI error, anything) is retried every minute with no fixed attempt limit; the only stop is the night cutoff below, when the pending ping is dropped. A single provider failure does not crash the scheduler. One short result line per attempt is written to stdout and `pinger.log`.

**Night cutoff.** No ping (scheduled, catch-up or retry) may start between `night_cutoff` (default `02:00`, configurable) and the start time (07:00). At the cutoff any pending or retrying ping is dropped and the next day starts at the start time. Pings before the cutoff (22:06, or a chain ping at 01:30) are allowed.

**Boot and missed-ping catch-up.** Every loop tick, and on startup or boot, the scheduler checks whether a ping is due: the next ping is `max(next scheduled slot, last successful ping + gap)`. If the machine boots at 09:30 with a 07:00 slot and nothing pinged since, the ping happens at 09:30, then 14:32, then 19:34, and the next day starts at the start time. A boot at 03:00 (inside the night) waits until 07:00. A ping is never sent while a window opened by the pinger is still active, because the next ping is never earlier than the last success plus the gap. A restart in the middle of a retry round does not repeat it.

**Reading the real 5-hour window.** (Claude; see below for Codex.) Other Claude use on the same subscription (overnight agents, the phone app) opens windows a fixed schedule cannot see: if an agent worked until 03:30, its window runs to about 08:30 and a ping at 07:00 would be wasted. So whenever a Claude ping is due (a slot, the 07:00 day start, or boot catch-up) the pinger first reads the current window's reset time:

- **No window open:** ping immediately.
- **Window open:** do not ping. Wait until exactly 1 minute after its reset, ping then, and continue the usual `last ping + gap` rhythm from that ping (07:00 with a window resetting at 08:38 gives a ping at 08:39, then 13:41, then 18:43). The reading is reused while waiting (no polling every tick) and re-read just before pinging, so if somebody opened a new window right after the reset the ping waits again.
- **Source unavailable (`none`):** exactly the fixed behavior described above.

The night cutoff above also covers deferred pings: a ping delayed past the cutoff moves to the start time (where the window is read again). Retries (every minute), the fresh session, and no tools are unchanged.

Reset sources, tried in order (`window_source = "auto"` in the config; `usage`, `local-sessions` or `off` force one or disable the feature):

1. **`usage`**: `five_hour.resets_at` from `GET https://api.anthropic.com/api/oauth/usage`, the endpoint behind the Claude Code CLI's `/usage` display (it also returns `five_hour.utilization` and the weekly figures). It is called with the CLI's own local login: the OAuth access token in `~/.claude/.credentials.json` (or `$CLAUDE_CONFIG_DIR/.credentials.json`) as a bearer token plus the header `anthropic-beta: oauth-2025-04-20`. The token is read at call time, sent only to that URL, and never logged, stored, copied or committed; failure messages contain only an error class or HTTP status. The pinger never refreshes tokens itself: the access token lasts hours and is renewed by the CLI on its next use, so after a long quiet spell the token can be expired and the pinger falls back to source 2 instead of making a doomed request. No open window is reported as `five_hour` being null, having no `resets_at`, or a reset already in the past.
2. **`local-sessions`**: if source 1 fails, the window is reconstructed from the timestamps of Claude Code session records under `~/.claude/projects/**/*.jsonl` of the last 36 hours: the first activity after the previous window ended starts a window of five hours. Only each record's `timestamp` field (or the file's modification time if it has none) is kept; message content is never stored or logged. The pinger's own successful ping is added as an activity (its session leaves no record). This sees only Claude Code on this machine, not the phone or other computers, and its estimate can differ from the real reset by a few minutes (in a live comparison it was 6 minutes later, which errs on the safe side).
3. **`none`**: neither could be read; the fixed schedule applies.

Fragility: the usage endpoint is not a documented public API. It, its beta header, the credentials file location and layout (credentials are in the macOS keychain, not a file, on macOS), and the response fields can change without notice; the pinger then logs a short reason and falls back. Treat the usage source as best effort and check the log (`reset source=...` lines) after CLI upgrades.

**Codex window.** The same rules use Codex's own reading and state. `usage` asks `codex app-server` for `account/rateLimits/read` (the 300-minute window's `resetsAt`; it consumes no usage and the CLI handles its own login). An unused window ending a full five hours from now is treated as not open, unless the pinger just opened it. If that fails, `local-sessions` uses only the timestamps of `~/.codex/sessions/**/*.jsonl` (or `$CODEX_HOME`) plus the pinger's own last success, never content; otherwise the fixed schedule applies. `window_source` controls both providers. The app-server interface is marked experimental by Codex and can change.

**What the log shows.** Lines name the provider (`claude` or `codex`), for example `codex model=gpt-6-luna ok` or `codex model=gpt-6-luna fail <reason>`. Whenever a reading is taken: `... claude reset source=usage: window resets at 08:38` (or `no open window`, or `window unknown, using the fixed schedule` with the reason for the failing source). After each successful Claude ping the reset time is read again: `claude window resets at 13:39 (source usage)`, which proves the ping opened a window. If the reset is not about ping + 5 hours (more than an hour earlier or five minutes later), or there is no open window at all, a `warning` line is logged instead; if nothing could be read, `could not confirm the new window (reset source none)`. `pinger schedule` also prints the current `claude window: resets at HH:MM (source ...)` (and `codex window: ...`) and plans the day around it.

State is kept per provider in the state file (default `.pinger-state.json`): the time of the last successful ping and the start of the last attempt round, written before the round runs so restarts never cause duplicate pings. `pinger ping-now` records its successes too. Older state files in the previous format are ignored.

The CLI arguments are verified against the installed `claude --help` and `codex exec --help` output. Claude uses documented `--print`, optional `--model`/`--effort`, `--tools`, and `--no-session-persistence` flags. Codex uses `exec --skip-git-repo-check --ephemeral --ignore-user-config --model`, `-c model_reasoning_effort=low`, `--sandbox read-only`, and `--cd`. If a future CLI version changes these options, check its help before updating the command builder. Official references: [Claude Code CLI usage](https://docs.anthropic.com/en/docs/claude-code/cli-usage) and [Codex CLI documentation](https://developers.openai.com/codex/cli/).

## Choosing your schedule

Choose a start time near when you usually wake up or begin work. Three pings cover a typical day. Four pings add one more late-day reset, if you need a window later at night; each additional ping also makes a provider request.

Pings are never started between the night cutoff (`night_cutoff`, default 02:00) and the start time, so choose the start time and ping count to cover your day.

For example, start at 08:00 with a 302-minute gap to get approximately 08:00, 13:02, and 18:04. Set `pings_per_day = 4` for another ping at 23:06. Keep the start time local to the intended daily routine.

## Install, configure, and run

Python 3.11 or newer is required. The scheduler uses only the Python standard library. Install the package in a virtualenv (`python3 -m venv .venv && .venv/bin/pip install .`) or use the automated deployment below, then copy `config.example.toml` to `config.toml` and edit it. The config file is ignored by Git. Authentication stays in each CLI's own login; this tool does not store API keys.

Check today's plan with `pinger schedule`; it takes the last ping into account (`09:30 (done)`, then the projected `14:32`, `19:34`; `(due now)` marks a ping that would run on the next tick). Send one immediate request per enabled provider with `pinger ping-now`. Start the persistent scheduler with `pinger run`. These commands use `config.toml` in the current directory; pass `--config /path/to/config.toml` to choose another file.

### systemd user service (automatic)

Deployment (`.linko-deploy.json` and `scripts/`) sets everything up; no manual unit is needed:

- Installs the tool into a dedicated venv, `~/.local/share/5h-bot-pinger/venv` (no `pip --user`, which externally-managed Pythons block).
- Writes `~/.config/systemd/user/pinger.service` (`ExecStart=<venv>/bin/pinger run --config ~/.config/5h-bot-pinger/config.toml`, `Restart=always`, `RestartSec=30`, `WantedBy=default.target`, plus `Environment=HOME=...` and `Environment=PATH=...`), then runs `systemctl --user daemon-reload`, `enable` and `restart`.
- The unit sets `HOME` and a `PATH` that starts with the directory of the `claude` binary resolved at deploy time (`command -v claude`, then `~/.local/bin` and `~/.claude/local`), because systemd user services get a minimal environment. If `claude` is not found, deploy warns and the health check fails; install and log in to Claude Code, then redeploy.
- Creates `~/.config/5h-bot-pinger/config.toml` from `config.example.toml` only if it does not exist (Claude and Codex enabled); log and state files go under `~/.local/share/5h-bot-pinger/`. An existing config is not overwritten, apart from two migrations: the old Haiku lines (above), and a one-time switch to `[codex] enabled = true`, `model = "gpt-6-luna"` (marker `.codex-enabled-migration` in the data directory, so disabling Codex afterwards sticks).
- Adds the `codex` directory to the unit's `PATH`; a missing `codex` only logs a warning. Log in once with `codex login` (ChatGPT).
- Tries `loginctl enable-linger "$USER"` so the service runs without a login session. If that is not allowed without sudo, deploy logs a warning and continues; run the command yourself once.

Inspect output with `journalctl --user -u pinger.service`. XDG_DATA_HOME and XDG_CONFIG_HOME are honored.

### Deployment hooks

- `scripts/backup.sh` saves the first parent revision to `.deploy-backups/` (override with `PINGER_DEPLOY_BACKUP_DIR`; ignored by Git) and records whether the unit and venv existed.
- `scripts/health.sh` requires `systemctl --user is-active pinger.service`, a `claude` executable in the directory list of the unit's `PATH`, and a successful `pinger schedule` with the deployed config.
- `scripts/rollback.sh` rebuilds the previous venv and restores the previous unit; on a first install it stops, disables and removes the new unit and venv, tolerating "not loaded".

A failing provider (missing binary, not logged in, no subscription, unreachable) only affects itself: each provider pings and retries on its own (every minute until it succeeds or the night cutoff), and unexpected errors in the scheduler loop are logged while it keeps running.

### Cron alternative

Cron is less suitable because it cannot keep the scheduler running to catch up missed pings after a boot. To launch it at boot, add `@reboot cd /path/to/checkout && /path/to/pinger run` to your crontab. The process must remain running; configure cron's environment and paths appropriately.

The application log defaults to `pinger.log` in the current directory. It contains timestamps, provider names, model names, outcome, the window reset times and source described above, and a short failure reason. On failures it records only the short redacted reason described above, never credentials.

## Cost

The requests use the configured small model and a very short prompt, and isolation avoids loading project files and tools, which helps keep input small. The exact amount charged or usage consumed depends on provider pricing and the CLI's hidden system context; “near-zero” is not “free.” Each request may count slightly toward weekly subscription limits.

## Limitations and disclaimer

This relies on the providers' current five-hour window behavior, which can change and may vary by plan. It cannot guarantee available capacity or a reset at a precise time. Use the CLIs and subscriptions within their providers' terms. This project is not affiliated with Anthropic or OpenAI.

## License

MIT. See [LICENSE](LICENSE).
