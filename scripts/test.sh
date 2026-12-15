#!/usr/bin/env bash
set -euo pipefail

cookie_jar=$(mktemp)
trap 'rm -f "$cookie_jar"' EXIT

app_a=$(docker compose port app-a 80)
app_b=$(docker compose port app-b 80)

for address in "$app_a" "$app_b"; do
  curl --fail --silent --show-error --max-time 5 --retry 30 \
    --retry-delay 2 --retry-connrefused "http://$address/ready" > /dev/null
done

a=$(curl --fail --silent --show-error -c "$cookie_jar" "http://$app_a/")
docker compose stop app-a
b=$(curl --fail --silent --show-error -b "$cookie_jar" "http://$app_b/")

printf '%s\n%s\n' "$a" "$b"
jq -es '
  length == 2 and
  .[0].instance != .[1].instance and
  .[0].session_visits == 1 and .[1].session_visits == 2 and
  .[1].database_visits == (.[0].database_visits + 1)
' <<< "$a"$'\n'"$b" >/dev/null
