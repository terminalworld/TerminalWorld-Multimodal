#!/usr/bin/env bash
set -u

# A handler (not an ignore) keeps the relaunch loop alive through a stray
# Ctrl-C or Ctrl-\ while Termshark and its tshark children keep the default
# dispositions.
trap ':' INT QUIT

# Termshark stops itself on Ctrl-Z (SIGSTOP, which cannot be ignored), and with
# no job-control shell nothing would ever resume it. Without job control this
# script and everything it starts share one process group, so a watchdog
# continues the group the way `fg` would. A subshell drops the INT/QUIT
# handlers above, so it ignores those itself to survive the same keys.
( trap '' INT QUIT; while sleep 1; do kill -CONT 0 2>/dev/null; done ) &

while true; do
  termshark -r /opt/task/chronoslease_overlap.pcap
  printf '\nTermshark closed; restoring the ChronosLease audit...\n'
  sleep 1
done
