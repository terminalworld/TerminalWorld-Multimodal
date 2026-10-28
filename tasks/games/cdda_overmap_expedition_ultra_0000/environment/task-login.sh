#!/usr/bin/env bash
set -euo pipefail
exec tmux -S /run/cdda-agent/tmux.sock attach-session -t cdda-mission
