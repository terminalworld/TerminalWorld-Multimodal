#!/bin/sh
trap '' INT TSTP
while true; do
  python3 /opt/workflow-runtime/safe_vd.py /workspace/tables/detector_validation.tsv
  sleep 1
done
exec sleep infinity
