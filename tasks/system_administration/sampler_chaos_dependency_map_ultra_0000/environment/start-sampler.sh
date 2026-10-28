#!/usr/bin/env bash
# Window 0: the drill telemetry ticker (once per container) and Sampler.
set -u

pidfile=/run/sampler/ticker.pid
if ! { [ -s "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; }; then
  /usr/local/bin/drill-ticker &
  echo $! > "$pidfile"
fi
# Let the first values land before Sampler's first sample.
sleep 0.5

while true; do
  cp /opt/task/dashboard.yml /run/sampler/dashboard.yml
  # Sampler links ALSA for its alert sounds; with no sound device it prints
  # config errors to stderr over the dashboard.
  sampler --config /run/sampler/dashboard.yml 2>/dev/null
  printf '\nSampler exited; restarting the dashboard...\n'
  sleep 1
done
