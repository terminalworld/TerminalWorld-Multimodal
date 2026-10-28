#!/usr/bin/env bash
set -euo pipefail
exec tmux -S /run/asciipatrol-agent/tmux.sock attach-session -t asciipatrol-mission
