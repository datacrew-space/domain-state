#!/usr/bin/env bash
# VENDORED from jaewilson07/datacrew-site scripts/r2-publish.sh — the canonical copy.
# Do not edit here: change it there, then copy it across (ADR-038).
# Upload one artifact to the package-index R2 bucket (ADR-038).
#
#   scripts/r2-publish.sh <object-key> <file> [--overwrite] [--source <text>]
#
#   <object-key>  key below /packages/, e.g. "cl/cl-1.4.3-py3-none-any.whl"
#                 or "private/<pkg>/<wheel>".
#   --overwrite   allow replacing an existing object. No published object
#                 needs it any more (crew-logger-ts's packument is assembled
#                 from immutable versions/<v>.json manifests), and the bucket
#                 lock rule refuses it on every locked prefix anyway. A
#                 distribution file must never be overwritten: uv.lock pins
#                 its sha256, so a changed file under a published name breaks
#                 every lockfile that references it.
#   --source      provenance, stored as x-amz-meta-source (e.g. "repo@tag sha").
#
# Env (never echoed):
#   R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY  — bucket-scoped token
#   R2_BUCKET        default: datacrew-packages
#   R2_ENDPOINT      default: https://$R2_ACCOUNT_ID.r2.cloudflarestorage.com
#                    (override to point at a local S3 for testing)
#
# Idempotent: re-running a publish whose object already exists with the SAME
# sha256 succeeds (so a retried CI job is safe); a DIFFERENT sha256 under an
# existing name fails. Uses curl --aws-sigv4 so it needs nothing beyond curl
# 7.75+, sha256sum and python3 (for the secret scan).
#
# CANONICAL COPY. Each source repo (hector-dcs/crew-dcs, hector-dcs/crew-logger,
# jaewilson07/dc-auth) vendors this file and scan-artifact-secrets.py under
# .github/scripts/ rather than checking out this private repo just to publish.
# Change them here first, then copy them across.

set -euo pipefail

usage() { sed -n '2,20p' "$0" >&2; exit 2; }

[[ $# -ge 2 ]] || usage
KEY="$1"; FILE="$2"; shift 2
OVERWRITE=0
SOURCE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --overwrite) OVERWRITE=1; shift ;;
    --source) SOURCE="$2"; shift 2 ;;
    *) usage ;;
  esac
done

: "${R2_ACCESS_KEY_ID:?R2_ACCESS_KEY_ID is not set}"
: "${R2_SECRET_ACCESS_KEY:?R2_SECRET_ACCESS_KEY is not set}"
BUCKET="${R2_BUCKET:-datacrew-packages}"
if [[ -z "${R2_ENDPOINT:-}" ]]; then
  : "${R2_ACCOUNT_ID:?R2_ACCOUNT_ID (or R2_ENDPOINT) is not set}"
  R2_ENDPOINT="https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
fi

[[ -f "$FILE" ]] || { echo "r2-publish: no such file: $FILE" >&2; exit 1; }
case "$KEY" in
  /*|*..*|*//*) echo "r2-publish: refusing suspicious key: $KEY" >&2; exit 1 ;;
esac

# Nothing credential-shaped goes into the bucket: the public half is anonymous
# and published objects are immutable, so a leak could not be quietly undone.
python3 "$(dirname "$0")/scan-artifact-secrets.py" "$FILE"

case "$FILE" in
  *.json) CONTENT_TYPE="application/json" ;;
  *) CONTENT_TYPE="application/octet-stream" ;;
esac

SHA256=$(sha256sum "$FILE" | cut -d' ' -f1)
URL="${R2_ENDPOINT%/}/${BUCKET}/${KEY}"

# Credentials go to curl on stdin-free config, never on the command line where
# `ps` could see them.
CURL_CFG=$(mktemp)
trap 'rm -f "$CURL_CFG"' EXIT
chmod 600 "$CURL_CFG"
printf 'user = "%s:%s"\n' "$R2_ACCESS_KEY_ID" "$R2_SECRET_ACCESS_KEY" > "$CURL_CFG"

s3() {
  curl --silent --show-error --config "$CURL_CFG" --aws-sigv4 "aws:amz:auto:s3" "$@"
}

# x-amz-content-sha256 = the real payload hash: curl signs it instead of
# UNSIGNED-PAYLOAD, so R2 rejects a body that was corrupted in transit.
headers=(-H "Content-Type: ${CONTENT_TYPE}" -H "x-amz-meta-sha256: ${SHA256}"
  -H "x-amz-content-sha256: ${SHA256}")
[[ -n "$SOURCE" ]] && headers+=(-H "x-amz-meta-source: ${SOURCE}")
[[ "$OVERWRITE" -eq 0 ]] && headers+=(-H "If-None-Match: *")

STATUS=$(s3 -o /dev/null -w '%{http_code}' -X PUT "${headers[@]}" --upload-file "$FILE" "$URL")

case "$STATUS" in
  200)
    echo "r2-publish: uploaded ${KEY} (sha256=${SHA256})"
    ;;
  412)
    # Already published. Same bytes → a retried job; fine. Different → refuse.
    REMOTE=$(s3 --fail -I "$URL" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-amz-meta-sha256"{print $2}')
    if [[ "$REMOTE" == "$SHA256" ]]; then
      echo "r2-publish: ${KEY} already published with identical sha256 — nothing to do"
    else
      echo "r2-publish: ${KEY} already exists with a DIFFERENT sha256 (${REMOTE:-unknown})." >&2
      echo "            Published versions are immutable — bump the version instead." >&2
      exit 1
    fi
    ;;
  *)
    echo "r2-publish: PUT ${KEY} failed with HTTP ${STATUS}" >&2
    exit 1
    ;;
esac

# Read back and verify what landed is what we built.
# --fail: an error body (403/404 XML) must not be hashed and reported as a
# mismatch — it is a failed read, and says so.
GOT=$(s3 --fail "$URL" | sha256sum | cut -d' ' -f1)
if [[ "$GOT" != "$SHA256" ]]; then
  echo "r2-publish: read-back sha256 mismatch for ${KEY}: ${GOT} != ${SHA256}" >&2
  exit 1
fi
echo "r2-publish: verified ${KEY}"
