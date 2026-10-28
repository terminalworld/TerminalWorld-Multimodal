#!/bin/sh
set -eu
mkdir -p /workspace/evidence
cp /opt/task-inputs/urls /workspace/urls
cp /opt/task-inputs/config /workspace/config
chmod +x /opt/task-inputs/start.sh
