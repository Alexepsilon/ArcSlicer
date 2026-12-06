#!/usr/bin/env bash
# Installs the bot, the Compound v3 engine and the monitor as systemd user services that start at boot and restart on failure.
# Usage: scripts/linux/install.sh [config file]      (default: config.toml if present, else config.arbitrum.toml)
# Works on any Linux with systemd: a home server, a Raspberry Pi 4/5, or a small VPS.
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT="$PWD"
CONFIG="${1:-$( [ -f config.toml ] && echo config.toml || echo config.arbitrum.toml )}"

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

# Live mode reads the key from here. The file is outside the repo and readable only by you.
SECRETS="$HOME/.config/liqbot/secret.env"
mkdir -p "$(dirname "$SECRETS")"
[ -f "$SECRETS" ] || { echo "# LIQBOT_PRIVATE_KEY=0x...   (live mode only)" > "$SECRETS"; }
chmod 600 "$SECRETS"

UNITS="$HOME/.config/systemd/user"
mkdir -p "$UNITS"
cat > "$UNITS/liqbot.service" <<UNIT
[Unit]
Description=Liquidation bot ($CONFIG)
After=network-online.target

[Service]
WorkingDirectory=$ROOT
EnvironmentFile=-$SECRETS
ExecStart=$ROOT/.venv/bin/python -m liqbot -c $CONFIG run
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT
cat > "$UNITS/liqbot-compound.service" <<UNIT
[Unit]
Description=Liquidation bot, Compound v3 engine ($CONFIG)
After=network-online.target

[Service]
WorkingDirectory=$ROOT
EnvironmentFile=-$SECRETS
ExecStart=$ROOT/.venv/bin/python -m liqbot -c $CONFIG compound
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT
cat > "$UNITS/liqbot-monitor.service" <<UNIT
[Unit]
Description=Liquidation bot monitor (read-only, 127.0.0.1:8787)

[Service]
WorkingDirectory=$ROOT
ExecStart=$ROOT/.venv/bin/python -m liqbot -c $CONFIG monitor
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now liqbot.service liqbot-compound.service liqbot-monitor.service
loginctl enable-linger "$USER" 2>/dev/null || sudo loginctl enable-linger "$USER" || true   # keep running after logout

echo "Running. Logs:    journalctl --user -u liqbot -f"
echo "Monitor:          http://127.0.0.1:8787"
echo "From your phone:  tailscale serve --bg 8787     (never 'tailscale funnel')"
