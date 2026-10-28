#!/usr/bin/env bash
set -u
printf 'Opening cascade coincidence controller...\n'
while true; do
  /usr/local/bin/orca --bpm 60 /app/mission.orca
  status=$?
  printf '\nORCA exited (status %s); restarting visual task...\n' "$status"
  sleep 1
done

