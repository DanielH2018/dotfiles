#!/usr/bin/env bash
# Runs the built image the way the homelab's artifacts pod runs it, and checks what a reader
# behind Traefik would see: a read-only root filesystem, a read-only artifact tree, a uid the
# image does not name, and every request carrying the public Host.
#
# Usage: smoke-image.sh <image>
set -euo pipefail

image=$1
work=$(mktemp -d)
name="artifact-smoke-$$"
host=artifacts.example.com
port=18080
trap 'docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$work"' EXIT

mkdir -p "$work/tree/daniel-box" "$work/tree/agent" "$work/stars"
printf '<html><head><title>Smoke plan</title></head><body>plan</body></html>\n' \
  >"$work/tree/daniel-box/plan.html"
printf '<html><body>report</body></html>\n' >"$work/tree/agent/report.html"
chmod -R a+rX "$work/tree"
chmod 777 "$work/stars"

docker run -d --name "$name" --read-only --user 23456:23456 \
  -v "$work/tree:/srv/artifacts:ro" -v "$work/stars:/srv/stars" \
  -e ARTIFACTS_ROOT=/srv/artifacts -e ARTIFACTS_STARS_FILE=/srv/stars/stars.txt \
  -e "ARTIFACTS_ALLOWED_ORIGINS=https://$host" \
  -e ARTIFACTS_SANDBOXED_HOSTS=agent \
  -p "127.0.0.1:$port:8080" "$image" >/dev/null

sandboxed() {
  curl -s -D - -o /dev/null -H "Host: $host" "http://127.0.0.1:$port$1" |
    grep -ci '^content-security-policy:.*sandbox' || true
}

status() {
  curl -s -o /dev/null -w '%{http_code}' -H "Host: $1" "${@:3}" "http://127.0.0.1:$port$2"
}

expect() {
  local want=$1 got=$2 what=$3
  if [[ "$got" != "$want" ]]; then
    echo "FAIL $what: got $got, want $want" >&2
    docker logs "$name" >&2
    exit 1
  fi
  echo "ok   $what"
}

for _ in $(seq 50); do
  [[ "$(status "$host" /healthz)" == 200 ]] && break
  sleep 0.2
done

expect 200 "$(status "$host" /healthz)" "healthz answers the public Host"
expect 200 "$(status "$host" /)" "the GUI serves"
expect 200 "$(status "$host" /favicon.ico)" "the favicon serves"
expect 200 "$(status "$host" /a/daniel-box/plan.html)" "an artifact serves"
expect 403 "$(status evil.example.com /healthz)" "a foreign Host is refused"

expect 1 "$(sandboxed /a/agent/report.html)" "a sandboxed tree's page has its own origin"
expect 0 "$(sandboxed /a/daniel-box/plan.html)" "another tree's page keeps the server's origin"

index=$(curl -s -H "Host: $host" "http://127.0.0.1:$port/api/index.json")
expect 1 "$(grep -c '"title": "Smoke plan"' <<<"$index" || true)" "the index lists the artifact"

star='{"host": "daniel-box", "path": "plan.html", "starred": true}'
expect 200 "$(status "$host" /api/star -X POST -H "Origin: https://$host" \
  -H 'Content-Type: application/json' -d "$star")" "a star POST succeeds"
expect daniel-box/plan.html "$(cat "$work/stars/stars.txt")" "the star reaches the star list"

trash='{"host": "daniel-box", "path": "plan.html"}'
expect 403 "$(status "$host" /api/trash -X POST -H "Origin: https://$host" \
  -H 'Content-Type: application/json' -d "$trash")" "trash is off"
