#!/bin/bash
# Install or refresh IPSC2-MONITOR on every System X master in fleet.env (not xpeer).
# Run from a workstation with root SSH: bash deploy/fleet-install.sh
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KEY="${SSH_KEY:-$HOME/.ssh/systemx_prod}"
MAP="${FLEET_ENV:-$ROOT/deploy/fleet.env}"
INSTALL="$ROOT/deploy/install.sh"

if [ ! -f "$INSTALL" ]; then
  echo "Missing $INSTALL" >&2
  exit 1
fi
if [ ! -f "$MAP" ]; then
  echo "Missing $MAP" >&2
  exit 1
fi

failed=0
while IFS='|' read -r host port title country selfcare || [ -n "${host:-}" ]; do
  [[ "$host" =~ ^#.*$ || -z "${host// }" ]] && continue
  port="${port:-22}"
  echo "=== $host:$port ($title) ==="
  if ! scp -i "$KEY" -P "$port" -o BatchMode=yes -o ConnectTimeout=25 "$INSTALL" "root@${host}:/tmp/ipsc2-install.sh"; then
    echo "FAIL $host (scp)" >&2
    failed=$((failed + 1))
    continue
  fi
  if ! ssh -n -i "$KEY" -p "$port" -o BatchMode=yes -o ConnectTimeout=300 "root@${host}" \
    "chmod +x /tmp/ipsc2-install.sh && TITLE='${title}' CONTACT_COUNTRY='${country}' SELFCARE_URL='${selfcare}' bash /tmp/ipsc2-install.sh"; then
    echo "FAIL $host (install)" >&2
    failed=$((failed + 1))
    continue
  fi
  code="$(curl -fsS -o /dev/null -w '%{http_code}' --max-time 15 "https://${host}/legacy/" 2>/dev/null || echo ERR)"
  echo "OK $host /legacy => $code"
  if [ "$code" != 200 ]; then
    failed=$((failed + 1))
  fi
done < "$MAP"

if [ "$failed" -gt 0 ]; then
  echo "$failed host(s) failed" >&2
  exit 1
fi
echo "Fleet install complete."