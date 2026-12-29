#!/usr/bin/env bash
# Renders alertmanager.yml from alertmanager.yml.tmpl with SMTP and optional
# pager settings taken from the app .env. Values are extracted with grep/sed
# instead of sourcing the file, so no unrelated variables are ever exported.
set -euo pipefail

ENV_FILE="${VS_ALERTMANAGER_ENV_FILE:-/opt/video-studio/.env}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
TEMPLATE="${VS_ALERTMANAGER_TEMPLATE:-${SCRIPT_DIR}/alertmanager.yml.tmpl}"
OUTPUT="${VS_ALERTMANAGER_OUTPUT:-${SCRIPT_DIR}/alertmanager.yml}"
METRICS_TOKEN_OUT="${VS_METRICS_TOKEN_OUT:-${SCRIPT_DIR}/metrics_token}"
CHOWN_TARGET="${VS_ALERTMANAGER_CHOWN_TARGET:-}"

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

read_optional_env_value() {
  read_env_value "$1"
}

yaml_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  printf '%s' "$s"
}

apply_owner() {
  local target="$1"
  if [ "${VS_ALERTMANAGER_SKIP_CHOWN:-0}" = "1" ]; then
    return 0
  fi
  if [ -n "$CHOWN_TARGET" ]; then
    chown "$CHOWN_TARGET" "$target"
  elif [ "$(id -u)" -eq 0 ]; then
    chown 65534:65534 "$target"
  fi
}

RESEND_API_KEY="$(read_env_value RESEND_API_KEY)"
VS_ALERT_EMAIL_TO="$(read_env_value VS_ALERT_EMAIL_TO)"
VS_ALERT_EMAIL_FROM="$(read_env_value VS_ALERT_EMAIL_FROM)"
VS_HEARTBEAT_URL="$(read_env_value VS_HEARTBEAT_URL)"
VS_HEARTBEAT_TOKEN="$(read_env_value VS_HEARTBEAT_TOKEN)"
VS_METRICS_TOKEN="$(read_env_value VS_METRICS_TOKEN)"

[ -n "$RESEND_API_KEY" ] || die "RESEND_API_KEY is missing or empty in ${ENV_FILE}"
[ -n "$VS_ALERT_EMAIL_TO" ] || die "VS_ALERT_EMAIL_TO is missing or empty in ${ENV_FILE}"
[ -n "$VS_ALERT_EMAIL_FROM" ] || die "VS_ALERT_EMAIL_FROM is missing or empty in ${ENV_FILE}"
[ -n "$VS_HEARTBEAT_URL" ] && [ -n "$VS_HEARTBEAT_TOKEN" ] || die "VS_HEARTBEAT_URL/VS_HEARTBEAT_TOKEN missing in ${ENV_FILE}"
[ -n "$VS_METRICS_TOKEN" ] || die "VS_METRICS_TOKEN is missing or empty in ${ENV_FILE}"

VS_PAGERDUTY_ROUTING_KEY="$(read_optional_env_value VS_PAGERDUTY_ROUTING_KEY)"
VS_PAGER_WEBHOOK_URL="$(read_optional_env_value VS_PAGER_WEBHOOK_URL)"
VS_PAGER_BEARER_TOKEN="$(read_optional_env_value VS_PAGER_BEARER_TOKEN)"

if [ -n "$VS_PAGER_WEBHOOK_URL" ]; then
  case "$VS_PAGER_WEBHOOK_URL" in
    http://*|https://*) ;;
    *) die "VS_PAGER_WEBHOOK_URL must begin with http:// or https:// (got '${VS_PAGER_WEBHOOK_URL}')" ;;
  esac
fi

if [ -n "$VS_PAGERDUTY_ROUTING_KEY" ] || [ -n "$VS_PAGER_WEBHOOK_URL" ]; then
  PAGER_ROUTES_BLOCK='    - matchers:
        - severity =~ "page|critical"
      receiver: pager
      repeat_interval: 1h
      continue: true
    - matchers:
        - severity =~ "page|critical"
      receiver: email
      repeat_interval: 1h'

  PAGER_RECEIVER_BLOCK="  - name: pager"
  if [ -n "$VS_PAGERDUTY_ROUTING_KEY" ]; then
    escaped_pd_key="$(yaml_escape "$VS_PAGERDUTY_ROUTING_KEY")"
    PAGER_RECEIVER_BLOCK="${PAGER_RECEIVER_BLOCK}"$'\n'"    pagerduty_configs:"$'\n'"      - routing_key: \"${escaped_pd_key}\""$'\n'"        send_resolved: true"
  fi
  if [ -n "$VS_PAGER_WEBHOOK_URL" ]; then
    escaped_wh_url="$(yaml_escape "$VS_PAGER_WEBHOOK_URL")"
    PAGER_RECEIVER_BLOCK="${PAGER_RECEIVER_BLOCK}"$'\n'"    webhook_configs:"$'\n'"      - url: \"${escaped_wh_url}\""$'\n'"        send_resolved: true"
    if [ -n "$VS_PAGER_BEARER_TOKEN" ]; then
      escaped_wh_token="$(yaml_escape "$VS_PAGER_BEARER_TOKEN")"
      PAGER_RECEIVER_BLOCK="${PAGER_RECEIVER_BLOCK}"$'\n'"        http_config:"$'\n'"          authorization:"$'\n'"            type: Bearer"$'\n'"            credentials: \"${escaped_wh_token}\""
    fi
  fi
else
  PAGER_ROUTES_BLOCK='    - matchers:
        - severity =~ "page|critical"
      repeat_interval: 1h'
  PAGER_RECEIVER_BLOCK=""
fi

export RESEND_API_KEY VS_ALERT_EMAIL_TO VS_ALERT_EMAIL_FROM VS_HEARTBEAT_URL VS_HEARTBEAT_TOKEN
export PAGER_ROUTES_BLOCK PAGER_RECEIVER_BLOCK

umask 077
mkdir -p "$(dirname "$OUTPUT")" "$(dirname "$METRICS_TOKEN_OUT")"
tmp="$(mktemp "${OUTPUT}.tmp.XXXXXX")"
trap 'rm -f "$tmp"' EXIT

envsubst '${RESEND_API_KEY} ${VS_ALERT_EMAIL_TO} ${VS_ALERT_EMAIL_FROM} ${VS_HEARTBEAT_URL} ${VS_HEARTBEAT_TOKEN} ${PAGER_ROUTES_BLOCK} ${PAGER_RECEIVER_BLOCK}' \
  <"$TEMPLATE" >"$tmp"

if grep -qE '\$\{[A-Za-z_][A-Za-z0-9_]*\}' "$tmp"; then
  die "unresolved placeholder left in rendered template"
fi

if python3 -c "import yaml" >/dev/null 2>&1; then
  RENDERED_TMP="$tmp" python3 -c '
import os, sys, yaml
with open(os.environ["RENDERED_TMP"], encoding="utf-8") as fh:
    doc = yaml.safe_load(fh)
if not isinstance(doc, dict) or "route" not in doc or "receivers" not in doc:
    sys.exit(1)
' || die "rendered template is not valid Alertmanager YAML"
fi

chmod 600 "$tmp"
mv -f "$tmp" "$OUTPUT"
trap - EXIT
# Alertmanager and Prometheus run as nobody (65534); give them read access to their secrets, nobody else.
apply_owner "$OUTPUT"

printf '%s' "$VS_METRICS_TOKEN" > "$METRICS_TOKEN_OUT"
chmod 400 "$METRICS_TOKEN_OUT"
apply_owner "$METRICS_TOKEN_OUT"

echo "render-alertmanager.sh: wrote ${OUTPUT} (mode 600)"
