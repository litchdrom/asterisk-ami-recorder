#!/bin/sh
# Signed request to the MANGO OFFICE VPBX API.
#
#   MANGO_API_KEY=... MANGO_API_SALT=... \
#     ./scripts/mango_request.sh <endpoint-path> '<json body>'
#
# The endpoint path is relative to the base url, which is
# https://app.mango-office.ru/vpbx by default (MANGO_BASE_URL changes it).
#
# Examples:
#   # one employee
#   ./scripts/mango_request.sh config/users/request '{"extension":"307"}'
#
#   # the whole staff list + extra fields
#   ./scripts/mango_request.sh config/users/request \
#       '{"ext_fields":["general.user_id","general.sips","groups"]}'
#
#   # upload a recording for the recognition service
#   ./scripts/mango_request.sh offline_record/recognize \
#       '{"user_id":11,"from":"7001","to":"375291234567","direction":"OUT",
#         "created":"2026-12-02 00:00:00","member_channel":-1,"diarization":false}'
#
# The signature is:  sign = sha256(vpbx_api_key + json + vpbx_api_salt)
# The body is written to a file first, so the bytes that are signed and the
# bytes that are sent are guaranteed to be identical.
#
# The secrets can also live in a .env file (KEY=value, one per line):
#
#   MANGO_API_KEY=...
#   MANGO_API_SALT=...
#
# It is read from ./.env or from the file named by MANGO_ENV_FILE.  A variable
# that is already exported wins over the file.
set -eu

ENV_FILE="${MANGO_ENV_FILE:-.env}"
if [ -f "$ENV_FILE" ]; then
  while IFS= read -r _amr_line || [ -n "$_amr_line" ]; do
    case "$_amr_line" in
      ''|\#*) continue ;;
    esac
    _amr_line=$(printf '%s' "$_amr_line" | sed -e 's/^export[[:space:]]\{1,\}//')
    case "$_amr_line" in
      *=*) ;;
      *) continue ;;
    esac
    _amr_key=${_amr_line%%=*}
    _amr_value=${_amr_line#*=}
    _amr_key=$(printf '%s' "$_amr_key" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
    _amr_value=$(printf '%s' "$_amr_value" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
    case "$_amr_key" in
      [A-Za-z_]* ) ;;
      * ) continue ;;
    esac
    case "$_amr_value" in
      \"*\") _amr_value=${_amr_value#\"}; _amr_value=${_amr_value%\"} ;;
      \'*\') _amr_value=${_amr_value#\'}; _amr_value=${_amr_value%\'} ;;
    esac
    # an already exported variable wins over the file
    eval "_amr_present=\${$_amr_key+yes}"
    if [ -n "$_amr_present" ]; then continue; fi
    eval "$_amr_key=\"\$_amr_value\""
    export "$_amr_key"
  done < "$ENV_FILE"
  unset _amr_line _amr_key _amr_value _amr_present || true
fi

PATH_PART="${1:?usage: mango_request.sh <endpoint-path> <json body>}"
JSON="${2:?usage: mango_request.sh <endpoint-path> <json body>}"

# the base url already ends with /vpbx, so a path that repeats it is trimmed
case "$PATH_PART" in
  /vpbx/*) PATH_PART=${PATH_PART#/vpbx} ;;
esac

: "${MANGO_API_KEY:?MANGO_API_KEY is required (Уникальный код вашей АТС)}"
: "${MANGO_API_SALT:?MANGO_API_SALT is required (Ключ для создания подписи)}"

BASE_URL="${MANGO_BASE_URL:-https://app.mango-office.ru/vpbx}"

BODY_FILE=$(mktemp)
trap 'rm -f "$BODY_FILE"' EXIT
printf '%s' "$JSON" > "$BODY_FILE"

if command -v sha256sum >/dev/null 2>&1; then
    SHA="sha256sum"
elif command -v shasum >/dev/null 2>&1; then
    SHA="shasum -a 256"
else
    echo "neither sha256sum nor shasum was found" >&2
    exit 1
fi

SIGN=$(printf '%s' "${MANGO_API_KEY}$(cat "$BODY_FILE")${MANGO_API_SALT}" \
       | $SHA | cut -d' ' -f1)

echo "body:  $(cat "$BODY_FILE")" >&2
echo "sign:  ${SIGN}" >&2

exec curl --request POST \
     --url "${BASE_URL}${PATH_PART}" \
     --form "vpbx_api_key=${MANGO_API_KEY}" \
     --form "sign=${SIGN}" \
     --form "json=<${BODY_FILE}"
