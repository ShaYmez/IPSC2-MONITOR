#!/bin/bash
# IPSC2-MONITOR — install or upgrade on a System X master (/legacy).
# Copyright (C) 2026 Shane Daley, M0VUB <shane@freestar.network>
set -euo pipefail

TITLE="${TITLE:?set TITLE (e.g. SystemX-Europe)}"
CONTACT_COUNTRY="${CONTACT_COUNTRY:-}"
SELFCARE_URL="${SELFCARE_URL:-/dashboard/sslogin.php}"

export DEBIAN_FRONTEND=noninteractive
if [ ! -x /opt/ipsc2-monitor/.venv/bin/pip ]; then
  apt-get update -qq
  apt-get install -y -qq git python3-venv python3.13-venv \
    || apt-get install -y -qq git python3-venv python3.11-venv \
    || apt-get install -y -qq git python3-venv
  rm -rf /opt/ipsc2-monitor/.venv
fi

if [ ! -d /opt/ipsc2-monitor/.git ]; then
  git clone --depth 1 https://github.com/ShaYmez/IPSC2-MONITOR.git /opt/ipsc2-monitor
else
  git -C /opt/ipsc2-monitor pull --ff-only
fi

if [ ! -x /opt/ipsc2-monitor/.venv/bin/pip ]; then
  python3 -m venv /opt/ipsc2-monitor/.venv
fi
/opt/ipsc2-monitor/.venv/bin/pip install --retries 10 --timeout 60 -q -r /opt/ipsc2-monitor/requirements.txt

mkdir -p /etc/rysen
if [ -f /etc/rysen/ipsc2mon.cfg ] && [ "${FORCE_CFG:-0}" != 1 ]; then
  echo "Keeping existing /etc/rysen/ipsc2mon.cfg (set FORCE_CFG=1 to replace)"
else
cat > /etc/rysen/ipsc2mon.cfg <<EOF
[RYSEN]
HOST = 127.0.0.1
PORT = 4321

[WEB]
HOST = 127.0.0.1
PORT = 8088
THEME = de

[SITE]
TITLE = ${TITLE}
CONTACT_NAME =
CONTACT_COUNTRY = ${CONTACT_COUNTRY}
CONTACT_EMAIL =
LASTHEARD_ROWS = 70
SELFCARE_URL = ${SELFCARE_URL}

[FILES]
PATH = /etc/rysen/json
PEER_FILE = peer_ids.json
SUBSCRIBER_FILE = user.csv
TGID_FILE = talkgroup_ids.json

[LOGGER]
LEVEL = INFO
EOF
chmod 644 /etc/rysen/ipsc2mon.cfg
fi

install -m 644 /opt/ipsc2-monitor/deploy/ipsc2mon.service /etc/systemd/system/ipsc2mon.service
install -m 644 /opt/ipsc2-monitor/deploy/apache-ipsc2.conf /etc/apache2/conf-available/ipsc2-monitor.conf

if [ -f /etc/apache2/conf-available/ipsc2-monitor.conf ]; then
  a2enconf ipsc2-monitor 2>/dev/null || true
fi
for f in /etc/apache2/sites-enabled/systemx.conf /etc/apache2/sites-enabled/systemx-le-ssl.conf; do
  if [ -f "$f" ] && ! grep -q "ipsc2-monitor.conf" "$f"; then
    sed -i "/Include \/etc\/apache2\/conf-available\/systemx-websocket.conf/a\\    Include /etc/apache2/conf-available/ipsc2-monitor.conf" "$f"
  fi
done
if ! grep -rq "ipsc2-monitor.conf" /etc/apache2/sites-enabled/ 2>/dev/null; then
  echo "Apache vhost is missing ipsc2-monitor.conf Include" >&2
  exit 1
fi

systemctl daemon-reload
systemctl enable --now ipsc2mon
apache2ctl configtest
systemctl reload apache2

git -C /opt/ipsc2-monitor log -1 --oneline
systemctl --no-pager --full status ipsc2mon | head -15