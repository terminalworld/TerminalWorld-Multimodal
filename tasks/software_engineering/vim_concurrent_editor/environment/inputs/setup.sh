#!/bin/sh
set -eu

mkdir -p /workspace
cp /opt/task/seed/RELEASE.md /workspace/RELEASE.md
cp /opt/task/seed/review-queue.txt /workspace/.review-queue
