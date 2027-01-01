#!/usr/bin/env bash
#
# Install the X-Ray plugin in an Amazon Managed Grafana workspace and wait until
# Grafana confirms it. Shared by seed-observability in both providers.
#
# Usage:  printf '%s\n' "$TOKEN" | install-amg-xray-plugin.sh <workspace-endpoint>
# The admin token comes on stdin and goes to curl on stdin: any local user can
# read a command argument in `ps`.
#
# Exit 0 only when Grafana lists the plugin as installed; otherwise a warning on
# stderr and exit 1. The plugin is optional, so callers continue.

set -uo pipefail

PLUGIN=grafana-x-ray-datasource
API="https://${1:?usage: install-amg-xray-plugin.sh <workspace-endpoint>}/api/plugins/$PLUGIN"
IFS= read -r TOKEN || true

grafana() { printf 'Authorization: Bearer %s\n' "$TOKEN" | curl -s --connect-timeout 10 -H @- "$@"; }

# Grafana downloads the plugin during this call, so give it time.
INSTALL_CODE=$(grafana -o /dev/null -w '%{http_code}' --max-time 180 -X POST \
  -H "Content-Type: application/json" "$API/install")

# An install can take a few minutes: check for about 3. A refused request (4xx)
# started nothing, so check only once. 409 means already installed.
TRIES=18
case "$INSTALL_CODE" in
  409) ;;
  4??) TRIES=1 ;;
esac

for i in $(seq 1 "$TRIES"); do
  [ "$i" -eq 1 ] || sleep 10
  RESP=$(grafana -w '\n%{http_code}' --max-time 10 "$API/settings")
  CHECK_CODE=${RESP##*$'\n'}
  # A proxy or login page can also answer 200, so the reply must name the plugin.
  if [ "$CHECK_CODE" = 200 ] &&
     [ "$(printf '%s' "${RESP%$'\n'*}" | jq -r '.id' 2>/dev/null)" = "$PLUGIN" ]; then
    echo "  X-Ray plugin installed (confirmed by Grafana)."
    exit 0
  fi
  case "$CHECK_CODE" in 401|403) break ;; esac
done

cat >&2 <<EOF
  WARNING: X-Ray plugin NOT confirmed in Grafana (install request: HTTP $INSTALL_CODE, last check: HTTP $CHECK_CODE).
    X-Ray panels will not work until it is installed. The rest of the setup continues.
    HTTP 000: no answer from Grafana. HTTP 401: the token was rejected or has expired.
    Otherwise check that the workspace configuration has "pluginAdminEnabled": true
    (aws grafana describe-workspace-configuration). Then a workspace admin can install
    X-Ray in Grafana under Administration > Plugins.
EOF
exit 1
