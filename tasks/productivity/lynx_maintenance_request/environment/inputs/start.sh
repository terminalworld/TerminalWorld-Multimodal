#!/bin/sh
set -eu
export HOME=/workspace
python3 /opt/task-inputs/server.py &
sleep 1
exec lynx -cfg=/workspace/lynx.cfg http://127.0.0.1:8765/
