#!/usr/bin/env bash
set -u
printf 'Opening Repair the ORCA generator-fabricated sequencer...\n'
while true; do
  /usr/local/bin/orca --bpm 90 /app/mission.orca
  status=$?
  printf '\nORCA exited (status %s); restarting visual task...\n' "$status"
  sleep 1
done
