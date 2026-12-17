# AGENTS.md

## About this project
`pinger.py` sends tiny scheduled requests through the Claude Code and Codex CLIs to open their 5-hour subscription windows. Both use the CLI's subscription login (never API keys), and each has its own schedule thread and window reading. `scripts/deploy.sh` installs a user systemd service and migrates the live config.

## Known pitfalls

