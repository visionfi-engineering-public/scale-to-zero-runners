#!/usr/bin/env bash
# Boot script of the always-on scheduler VM. Runs as root on every boot.
set -euo pipefail
meta() { curl -sf -H Metadata-Flavor:Google "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"; }

if ! python3 -c 'import jwt, cryptography' 2>/dev/null; then
  apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -yq python3-jwt python3-cryptography
fi
install -d /opt/scheduler
meta scheduler-py > /opt/scheduler/scheduler.py
meta scheduler-env > /opt/scheduler/env

cat > /etc/systemd/system/scheduler.service <<'UNIT'
[Unit]
Description=CI autoscaler and runner broker
Wants=network-online.target
After=network-online.target

[Service]
EnvironmentFile=/opt/scheduler/env
ExecStart=/usr/bin/python3 /opt/scheduler/scheduler.py
Restart=always
RestartSec=5
DynamicUser=yes
ProtectSystem=strict
ProtectHome=yes
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable scheduler.service
systemctl restart scheduler.service
