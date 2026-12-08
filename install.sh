#!/bin/bash
# Install nvfancurve. Usage: sudo ./install.sh [--start] [--checkmk]
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }
python3 -c 'import ctypes; ctypes.CDLL("libnvidia-ml.so.1")' 2>/dev/null \
  || { echo "libnvidia-ml.so.1 not found: install the NVIDIA driver first"; exit 1; }

install -d -m 755 /usr/local/lib/nvfancurve
install -m 755 -o root -g root nvfancurve.py /usr/local/lib/nvfancurve/nvfancurve.py
install -m 755 -o root -g root nvfancurve-ctl /usr/local/sbin/nvfancurve-ctl
install -m 644 -o root -g root nvfancurve.service /etc/systemd/system/nvfancurve.service
[ -f /etc/nvfancurve.json ] || install -m 644 -o root -g root nvfancurve.example.json /etc/nvfancurve.json

for a in "$@"; do
  case "$a" in
    --checkmk)
      install -d -m 755 /usr/lib/check_mk_agent/local
      install -m 755 -o root -g root contrib/checkmk/nvfancurve /usr/lib/check_mk_agent/local/nvfancurve
      echo "installed Checkmk local check";;
  esac
done

systemctl daemon-reload
echo "nvfancurve installed. Fans now: $(/usr/local/sbin/nvfancurve-ctl status | paste -sd' ')"
if [[ " $* " == *" --start "* ]]; then
  systemctl enable --now nvfancurve
  sleep 3
  systemctl --no-pager --lines=5 status nvfancurve || true
else
  echo "start with: sudo systemctl enable --now nvfancurve"
fi
