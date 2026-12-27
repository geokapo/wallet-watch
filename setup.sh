#!/usr/bin/env bash
# Setup for Raspberry Pi OS, Debian or Ubuntu. Run: bash setup.sh   (new keys: bash setup.sh reset)
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
[ "$(id -u)" -ne 0 ] || { echo "Run it without sudo."; exit 1; }
sudo apt-get update -qq
sudo apt-get install -y -qq python3-requests
[ "${1:-}" = reset ] && rm -f .env
if [ ! -f .env ]; then
  read -rsp "Telegram token (from @BotFather, hidden while you type): " T; echo
  read -rsp "OpenSea API key (hidden while you type): " K; echo
  [ -n "$T" ] && [ -n "$K" ] || { echo "Token or key is missing. Run it again."; exit 1; }
  read -rp "Your name (for the messages): " N
  read -rp "Your OpenSea name or 0x address (optional, to watch your own NFTs): " M
  read -rp "Traders to follow, comma separated (optional, you can add them later): " W
  read -rp "Now open your bot in Telegram, press Start, then press Enter here. "
  C=$(TG="$T" python3 - <<'PY'
import os, requests
try:
    r = requests.get(f"https://api.telegram.org/bot{os.environ['TG']}/getUpdates", timeout=20).json()
    ids = [u["message"]["chat"]["id"] for u in r.get("result", []) if u.get("message", {}).get("chat", {}).get("type") == "private"]
    print(ids[-1] if ids else "")
except Exception:
    print("")
PY
)
  if [ -n "$C" ]; then echo "Found your chat: $C"; else read -rp "Could not find your chat. Type your Telegram chat ID: " C; fi
  [ -n "$C" ] || { echo "Chat ID is missing. Run it again."; exit 1; }
  (umask 077; printf 'TELEGRAM_TOKEN=%s\nOPENSEA_API_KEY=%s\nCHAT_ID=%s\nOWNER_NAME=%s\nMY_PROFILE=%s\nTRADERS=%s\nBOT_LANG=en\nBUDGET_USD=25\nPOLL_SECONDS=300\nCHAINS=ethereum,robinhood,ink,base,ape_chain,megaeth\n' "$T" "$K" "$C" "$N" "$M" "$W" > .env)
fi
python3 wallet_watch_bot.py --check || {
  echo "Something above failed, so I did not start it. For a new token or key: bash setup.sh reset"; exit 1; }
sudo tee /etc/systemd/system/wallet-watch.service >/dev/null <<UNIT
[Unit]
Description=Wallet Watch Bot
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0
[Service]
User=$(id -un)
WorkingDirectory=$PWD
ExecStart=/usr/bin/python3 "$PWD/wallet_watch_bot.py"
Restart=always
RestartSec=15
NoNewPrivileges=true
[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable wallet-watch
sudo systemctl restart wallet-watch
sleep 4
systemctl is-active --quiet wallet-watch && echo "Running! Tap a button in your bot." || { journalctl -u wallet-watch -n 20 --no-pager; exit 1; }
