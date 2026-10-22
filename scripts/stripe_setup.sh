#!/usr/bin/env bash
# Create the Video Studio plan products and prices in Stripe TEST mode via the Stripe CLI.
# Idempotent: a lookup key that already has an active price is left alone.
#
#   scripts/stripe_setup.sh --pro-cents 1900 --business-cents 9900 [--currency usd] [--dry-run]
#
# Uses the Stripe CLI project "video-studio" (stripe login --project-name video-studio) and refuses
# to run against any other account name, so objects never land in another business's account.
set -euo pipefail

PROJECT="video-studio"
EXPECTED_ACCOUNT="${VS_STRIPE_ACCOUNT_NAME:-Video Studio}"
CURRENCY="usd"
DRY_RUN=0
PRO_CENTS=""
BUSINESS_CENTS=""

usage() { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pro-cents) PRO_CENTS="${2:-}"; shift 2 ;;
    --business-cents) BUSINESS_CENTS="${2:-}"; shift 2 ;;
    --currency) CURRENCY="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; usage ;;
  esac
done

for v in PRO_CENTS BUSINESS_CENTS; do
  if ! [[ "${!v}" =~ ^[1-9][0-9]*$ ]]; then
    echo "error: --$(echo "$v" | tr '[:upper:]_' '[:lower:]-') must be a positive integer (amount in cents)" >&2
    exit 2
  fi
done
[[ "$CURRENCY" =~ ^[a-z]{3}$ ]] || { echo "error: --currency must be a 3-letter ISO code, e.g. usd" >&2; exit 2; }

command -v stripe >/dev/null || { echo "error: the stripe CLI is not installed" >&2; exit 1; }

account_name="$(stripe config --list --project-name "$PROJECT" 2>/dev/null \
  | sed -n "s/^display_name *= *'\(.*\)'$/\1/p" | head -1)"
if [[ -z "$account_name" ]]; then
  echo "error: Stripe CLI project '$PROJECT' is not logged in; run: stripe login --project-name $PROJECT" >&2
  exit 1
fi
if [[ "$account_name" != "$EXPECTED_ACCOUNT" ]]; then
  echo "error: project '$PROJECT' is logged into '$account_name', expected '$EXPECTED_ACCOUNT'." >&2
  echo "       Set VS_STRIPE_ACCOUNT_NAME if the account is named differently." >&2
  exit 1
fi

# Test mode only: the CLI uses the test key unless --live is passed, and this script never passes it.
s() { stripe --project-name "$PROJECT" "$@"; }

obj_id() { python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])'; }
first_id() { python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]; print(d[0]["id"] if d else "")'; }

ensure_plan() {
  local lookup_key="$1" name="$2" cents="$3"
  local existing
  existing="$(s prices list -d "lookup_keys[]=$lookup_key" -d active=true | first_id)"
  if [[ -n "$existing" ]]; then
    echo "ok      $lookup_key already has active price $existing"
    return
  fi
  if (( DRY_RUN )); then
    echo "dry-run would create product '$name' and a monthly $CURRENCY $cents-cent price with lookup_key $lookup_key"
    return
  fi
  local product price
  product="$(s products create -d "name=$name" -d "metadata[lookup_key]=$lookup_key" | obj_id)"
  price="$(s prices create -d "product=$product" -d "unit_amount=$cents" -d "currency=$CURRENCY" \
    -d "recurring[interval]=month" -d "lookup_key=$lookup_key" | obj_id)"
  echo "created $lookup_key: product $product, price $price"
}

echo "Stripe account: $account_name (test mode)"
ensure_plan vs_pro_monthly "Video Studio Pro" "$PRO_CENTS"
ensure_plan vs_business_monthly "Video Studio Business" "$BUSINESS_CENTS"
