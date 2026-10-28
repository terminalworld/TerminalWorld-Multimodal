#!/usr/bin/env bash
set -u
printf 'Opening Refactor the ORCA six-channel trigger fabric...\n'
while true; do
  /usr/local/bin/orca --bpm 90 /app/mission.orca
  status=$?
  printf '\nORCA exited (status %s); restarting visual task...\n' "$status"
  sleep 1
done
