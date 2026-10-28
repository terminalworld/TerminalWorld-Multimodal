#!/bin/sh
set -eu
mkdir -p /workspace/state
calcurse -D /workspace/state -i /opt/task-inputs/todos.ics >/dev/null
chmod +x /opt/task-inputs/start.sh
