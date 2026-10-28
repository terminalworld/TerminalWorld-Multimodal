#!/bin/sh
trap '' INT TSTP
while true; do
  python3 /opt/workflow-runtime/safe_vd.py /workspace/tables/calibration.tsv /workspace/tables/candidates.tsv
  sleep 1
done
exec sleep infinity
