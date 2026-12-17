#!/bin/sh
set -eu
. "$(dirname -- "$0")/common.sh"
cd "$root"

install_venv "$root"

# Create the real config only if missing.
if [ ! -e "$config_file" ]; then
  mkdir -p "$(dirname -- "$config_file")"
  awk -v logpath="$app_dir/pinger.log" -v statepath="$app_dir/.pinger-state.json" '
    /^\[/ { section = $0 }
    /^log_file[ \t]*=/ { print "log_file = \"" logpath "\""; next }
    /^state_file[ \t]*=/ { print "state_file = \"" statepath "\""; next }
    { print }
  ' config.example.toml > "$config_file"
  echo "Created $config_file"
fi

# Migrate older live configs that forced Haiku/low effort for Claude: tiny Haiku pings
# may not open the 5-hour window. Only those exact old defaults are removed.
if [ -e "$config_file" ] && grep -q '^model[ \t]*=[ \t]*"haiku"' "$config_file"; then
  awk '
    /^\[/ { section = $0 }
    section == "[claude]" && /^model[ \t]*=[ \t]*"haiku"/ { next }
    section == "[claude]" && /^effort[ \t]*=[ \t]*"low"/ { next }
    { print }
  ' "$config_file" > "$config_file.tmp" && mv "$config_file.tmp" "$config_file"
  echo "Updated $config_file: Claude now uses the CLI default model"
fi

# One-time: enable Codex pings with the smallest ChatGPT-plan model in an existing live config. The marker keeps
# later owner edits (for example disabling Codex again) from being overridden by the next deploy.
codex_marker="$app_dir/.codex-enabled-migration"
if [ ! -e "$codex_marker" ]; then
  awk '
    function finish() {
      if (inside && !seen_enabled) print "enabled = true"
      if (inside && !seen_model) print "model = \"gpt-6-luna\""
      inside = 0
    }
    /^\[/ { finish(); if ($0 ~ /^\[codex\][ \t]*(#.*)?$/) { inside = 1; found = 1 } }
    inside && /^enabled[ \t]*=/ { print "enabled = true"; seen_enabled = 1; next }
    inside && /^model[ \t]*=/ { print "model = \"gpt-6-luna\""; seen_model = 1; next }
    { print }
    END {
      finish()
      if (!found) print "\n[codex]\nenabled = true\nmodel = \"gpt-6-luna\""
    }
  ' "$config_file" > "$config_file.tmp" && mv "$config_file.tmp" "$config_file"
  : > "$codex_marker"
  echo "Updated $config_file: Codex enabled with model gpt-6-luna"
fi

write_unit
systemctl --user daemon-reload
systemctl --user enable pinger.service
systemctl --user restart pinger.service

# Lingering lets the service run without a login session; never fatal.
if command -v loginctl >/dev/null 2>&1; then
  if loginctl enable-linger "$(id -un)" </dev/null >/dev/null 2>&1; then
    echo 'Lingering enabled'
  else
    echo "WARNING: could not enable lingering; run: loginctl enable-linger $(id -un)" >&2
  fi
fi
