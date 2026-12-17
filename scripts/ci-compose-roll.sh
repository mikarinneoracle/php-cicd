#!/usr/bin/env bash
set -euo pipefail

base=http://127.0.0.1:3000
: "${CONFIG_ID:?Missing saved CI Compose configuration ID}"
: "${GROUP_ID:?Missing CI Compose group ID}"
: "${IMAGE_DIGEST:?Missing OCIR image digest}"
[[ "$IMAGE_DIGEST" =~ ^sha256:[a-f0-9]{64}$ ]] || { echo 'Invalid image digest.' >&2; exit 1; }

payload=$(jq -nc --arg digest "$IMAGE_DIGEST" '{container:"php",digest:$digest}')
body=$(mktemp)
trap 'rm -f -- "$body"' EXIT
http=$(curl --silent --show-error --max-time 120 --output "$body" --write-out '%{http_code}' \
  -H 'Content-Type: application/json' --data "$payload" \
  "$base/api/autoscaling/groups/$GROUP_ID/rollouts?configId=$CONFIG_ID")
if [[ "$http" == 200 ]] && jq -e '.status == "already_deployed"' "$body" >/dev/null; then
  echo 'Both backends already use the requested image.'
  exit 0
fi

if [[ "$http" == 4?? ]]; then
  jq -r '.error // "CI Compose rejected the image rollout"' "$body" >&2
  exit 2
fi
if [[ "$http" != 202 ]] || ! job_id=$(jq -er '.jobId | strings' "$body"); then
  echo "CI Compose rollout submission returned HTTP $http without a job ID." >&2
  exit 1
fi
[[ "$job_id" =~ ^[a-f0-9-]{36}$ ]]
echo "CI Compose job $job_id"
status_url="$base/api/autoscaling/rolling-updates/$job_id?configId=$CONFIG_ID"

previous=''
for ((attempt=0; attempt<480; attempt++)); do
  job=$(curl --fail --silent --show-error --max-time 15 --retry 2 "$status_url")
  progress=$(jq -er '.job | [.status, .phase, .completed, .target] | @tsv' <<<"$job")
  if [[ "$previous" != "$progress" ]]; then
    printf '%s\n' "$progress"
    previous=$progress
  fi
  case $(jq -er '.job.status' <<<"$job") in
    complete) exit 0 ;;
    failed|cancelled|archived) jq -r '.job.error // .job.message' <<<"$job" >&2; exit 1 ;;
  esac
  sleep 5
done
printf 'Timed out waiting for CI Compose job %s.\n' "$job_id" >&2
exit 1
