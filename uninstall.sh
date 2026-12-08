#!/bin/bash
# Remove nvfancurve and hand the fans back to the driver. Usage: sudo ./uninstall.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
systemctl disable --now nvfancurve 2>/dev/null || true
[ -x /usr/local/sbin/nvfancurve-ctl ] && /usr/local/sbin/nvfancurve-ctl auto || true
rm -f /etc/systemd/system/nvfancurve.service /usr/local/sbin/nvfancurve-ctl \
      /usr/lib/check_mk_agent/local/nvfancurve
rm -rf /usr/local/lib/nvfancurve
systemctl daemon-reload
echo "nvfancurve removed (config /etc/nvfancurve.json kept). Fans are on automatic control."
