#!/usr/bin/env bash
set -euo pipefail

export HOME=/home/agent
export TERM=xterm-256color
socket=/run/atc-agent/tmux.sock

while ! tmux -S "$socket" has-session -t atc-mission 2>/dev/null; do
  sleep 0.1
done
exec tmux -S "$socket" attach-session -t atc-mission

