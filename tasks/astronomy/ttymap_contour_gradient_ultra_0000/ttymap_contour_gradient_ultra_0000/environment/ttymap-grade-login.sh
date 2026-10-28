#!/usr/bin/env bash
set -u

export HOME=/home/agent
export TERM=xterm-256color
export LANG=C.UTF-8
export LC_ALL=C.UTF-8
export XDG_CONFIG_HOME=/home/agent/.config
export XDG_DATA_HOME=/home/agent/.local/share
export XDG_CACHE_HOME=/home/agent/.cache
export TTYMAP_RUNTIME=/opt/ttymap-task/runtime

# ttymap owns the terminal for the whole episode. Terminal-generated
# signals may interrupt a view, but must never drop to a shell.
trap '' HUP INT QUIT TSTP

mkdir -p /app/run

printf 'Opening the Kanmuri Highlands gradient console...\n'
while true; do
  /usr/local/bin/ttymap
  status=$?
  printf '\nttymap exited (status %s); reopening without a shell...\n' "$status"
  sleep 1
done
