#!/usr/bin/env bash
set -uo pipefail

GOACCESS_ARGS=(
  -
  '--log-format=%h %e [%d:%t %^] "%r" %s %b "%R" "%u"'
  '--date-format=%d/%b/%Y'
  '--time-format=%T'
  --no-global-config
  --color-scheme=3
  --hl-header
  --hour-spec=min
  --agent-list
  --enable-panel=REMOTE_USER
  --http-method=yes
  --http-protocol=yes
)

while true; do
  python3 /opt/task/replay_stream.py | goaccess "${GOACCESS_ARGS[@]}"
  printf '\nGoAccess exited; restarting the incident stream...\n'
  sleep 2
done
