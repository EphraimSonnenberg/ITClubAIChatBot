#!/bin/bash
# Steve installer for a Debian/Ubuntu VM (Proxmox).
# Usage:  unzip steve.zip -d steve && cd steve && bash install.sh [--lan]
#
#   --lan   when this run creates config.json, set widget.bindHost to
#           0.0.0.0 so gui.py (or a browser) on another machine can reach
#           the VM - only on a trusted LAN. An existing config.json's
#           bindHost is never changed.
set -e

LAN=0
for arg in "$@"; do
  case "$arg" in
    --lan) LAN=1 ;;
    *) echo "unknown option: $arg (usage: bash install.sh [--lan])"; exit 1 ;;
  esac
done
# root in an LXC often has no sudo - only use it when we aren't root
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi

# STEVE_SETUP_SKIP_DEPS=1 skips packages and only runs the config step (used by the test suite)
if [ -z "${STEVE_SETUP_SKIP_DEPS:-}" ]; then
echo "== installing system packages =="
$SUDO apt-get update
$SUDO apt-get install -y python3 python3-pip python3-venv ffmpeg espeak-ng libopus0

echo "== creating venv + python packages =="
python3 -m venv venv
venv/bin/pip install --upgrade pip
venv/bin/pip install -r requirements.txt
fi

echo "== config =="
if [ ! -f config.json ]; then
  (umask 077 && cp config.example.json config.json)
  chmod 600 config.json
  # first install only: the model ships inside this zip, and --lan opens
  # the widget/control API to other machines. Existing configs are left alone.
  STEVE_LAN="$LAN" python3 - <<'EOF'
import json, os
cfg = json.load(open('config.json'))
cfg.setdefault('voice', {})['voskModelPath'] = 'vosk-model-en-us-0.42-gigaspeech'
msg = 'created config.json from config.example.json (local vosk model'
if os.environ.get('STEVE_LAN') == '1':
    cfg.setdefault('widget', {})['bindHost'] = '0.0.0.0'
    msg += ', bindHost=0.0.0.0'
with open('config.json.tmp', 'w') as f:
    json.dump(cfg, f, indent=2)
os.chmod('config.json.tmp', 0o600)
os.replace('config.json.tmp', 'config.json')
print(msg + ')')
EOF
else
  echo "config.json already exists - leaving it alone"
fi

echo
echo "== done =="
echo "IMPORTANT: edit config.json -> ai.ollamaUrl must point at the machine"
echo "running Ollama (e.g. http://192.168.1.10:11434), and on that machine"
echo "Ollama must listen on the LAN:  OLLAMA_HOST=0.0.0.0 ollama serve"
echo
echo "admin UI: http://<this machine>:8789/admin - sign in with the admin token that"
echo "Steve prints on first start (also saved as widget.adminToken in config.json)"
echo
echo "start Steve:            venv/bin/python run.py"
echo "start on boot (optional):"
echo "  sudo tee /etc/systemd/system/steve.service <<UNIT"
echo "  [Unit]"
echo "  Description=Steve AI Stream Companion"
echo "  After=network-online.target"
echo "  [Service]"
echo "  WorkingDirectory=$(pwd)"
echo "  ExecStart=$(pwd)/venv/bin/python run.py"
echo "  Restart=on-failure"
echo "  User=$USER"
echo "  [Install]"
echo "  WantedBy=multi-user.target"
echo "  UNIT"
echo "  sudo systemctl enable --now steve"
