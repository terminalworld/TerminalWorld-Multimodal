#!/usr/bin/env bash
set -u

while true; do
  date +%s.%N > /run/sampler/scenario-start
  cp /opt/task/dashboard.yml /run/sampler/dashboard.yml
  timeout --foreground 78s sampler --config /run/sampler/dashboard.yml
  printf '\nResetting the telemetry cycle...\n'
  sleep 2
done
