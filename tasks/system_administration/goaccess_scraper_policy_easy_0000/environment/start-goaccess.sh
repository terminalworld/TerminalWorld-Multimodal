#!/usr/bin/env bash
set -uo pipefail

while true; do
  python3 /opt/task/replay_stream.py | goaccess - \
    --log-format=COMBINED \
    --date-format='%d/%b/%Y' \
    --time-format='%T' \
    --no-global-config \
    --color-scheme=3 \
    --hl-header \
    --hour-spec=min \
    --agent-list \
    --http-method=yes \
    --http-protocol=yes

  printf '\nGoAccess exited; restarting the incident stream...\n'
  sleep 2
done
