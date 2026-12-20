#!/usr/bin/env bash
# Renders alertmanager.yml from alertmanager.yml.tmpl with SMTP settings taken
# from the app .env. Values are extracted with grep/sed instead of sourcing the
# file, so no unrelated variables are ever exported into the environment.
set -euo pipefail

ENV_FILE="/opt/video-studio/.env"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
TEMPLATE="${SCRIPT_DIR}/alertmanager.yml.tmpl"
OUTPUT="${SCRIPT_DIR}/alertmanager.yml"

die() {
  echo "render-alertmanager.sh: $*" >&2
  exit 1
}

[ -r "$ENV_FILE" ] || die "env file not readable: ${ENV_FILE}"
[ -r "$TEMPLATE" ] || die "template not readable: ${TEMPLATE}"
command -v envsubst >/dev/null 2>&1 || die "envsubst is required (package gettext-base)"

# Prints the value of KEY=VALUE from the last matching line of $ENV_FILE.
# Handles optional surrounding single or double quotes and a trailing CR.
read_env_value() {
  local key="$1" value
  value="$(grep -E "^[[:space:]]*${key}=" "$ENV_FILE" | tail -n 1 | sed -E "s/^[[:space:]]*${key}=//" || true)"
  value="${value%$'\r'}"
  if [ "${#value}" -ge 2 ]; then
    case "$value" in
      \"*\") value="${value:1:${#value}-2}" ;;
      \'*\') value="${value:1:${#value}-2}" ;;
    esac
  fi
  printf '%s' "$value"
}

RESEND_API_KEY="$(read_env_value RESEND_API_KEY)"
VS_ALERT_EMAIL_TO="$(read_env_value VS_ALERT_EMAIL_TO)"
VS_ALERT_EMAIL_FROM="$(read_env_value VS_ALERT_EMAIL_FROM)"

[ -n "$RESEND_API_KEY" ] || die "RESEND_API_KEY is missing or empty in ${ENV_FILE}"
[ -n "$VS_ALERT_EMAIL_TO" ] || die "VS_ALERT_EMAIL_TO is missing or empty in ${ENV_FILE}"
[ -n "$VS_ALERT_EMAIL_FROM" ] || die "VS_ALERT_EMAIL_FROM is missing or empty in ${ENV_FILE}"

export RESEND_API_KEY VS_ALERT_EMAIL_TO VS_ALERT_EMAIL_FROM

umask 077
tmp="$(mktemp "${OUTPUT}.tmp.XXXXXX")"
trap 'rm -f "$tmp"' EXIT

export VS_HEARTBEAT_URL VS_HEARTBEAT_TOKEN
VS_HEARTBEAT_URL="$(read_env_value VS_HEARTBEAT_URL)"
VS_HEARTBEAT_TOKEN="$(read_env_value VS_HEARTBEAT_TOKEN)"
[ -n "$VS_HEARTBEAT_URL" ] && [ -n "$VS_HEARTBEAT_TOKEN" ] || die "VS_HEARTBEAT_URL/VS_HEARTBEAT_TOKEN missing in ${ENV_FILE}"

envsubst '${RESEND_API_KEY} ${VS_ALERT_EMAIL_TO} ${VS_ALERT_EMAIL_FROM} ${VS_HEARTBEAT_URL} ${VS_HEARTBEAT_TOKEN}' \
  <"$TEMPLATE" >"$tmp"

if grep -qE '\$\{[A-Za-z_][A-Za-z0-9_]*\}' "$tmp"; then
  die "unresolved placeholder left in rendered template"
fi

chmod 600 "$tmp"
mv -f "$tmp" "$OUTPUT"
trap - EXIT
# Alertmanager and Prometheus run as nobody (65534); give them read access to their secrets, nobody else.
chown 65534:65534 "$OUTPUT"

VS_METRICS_TOKEN="$(read_env_value VS_METRICS_TOKEN)"
[ -n "$VS_METRICS_TOKEN" ] || die "VS_METRICS_TOKEN is missing or empty in ${ENV_FILE}"
printf '%s' "$VS_METRICS_TOKEN" > "${SCRIPT_DIR}/metrics_token"
chmod 400 "${SCRIPT_DIR}/metrics_token"
chown 65534:65534 "${SCRIPT_DIR}/metrics_token"

echo "render-alertmanager.sh: wrote ${OUTPUT} (mode 600)"
