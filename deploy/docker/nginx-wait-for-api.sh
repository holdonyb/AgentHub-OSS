#!/bin/sh
set -eu

# Docker restores restartable containers concurrently after a host reboot. Wait
# for the API readiness endpoint before nginx starts accepting traffic so the
# public health check never turns a normal recovery window into a 502.
api_host="${AGENTHUB_API_HOST:-api}"
api_port="${AGENTHUB_API_PORT:-8019}"
api_url="http://${api_host}:${api_port}/healthz"
max_attempts="${AGENTHUB_API_WAIT_ATTEMPTS:-60}"
attempt=1

while [ "$attempt" -le "$max_attempts" ]; do
    if wget -q -O /dev/null "$api_url"; then
        exit 0
    fi
    sleep 2
    attempt=$((attempt + 1))
done

echo "agenthub web startup timed out waiting for API readiness at ${api_url}" >&2
exit 1
