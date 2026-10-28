#!/bin/sh
trap '' INT TSTP
while true; do
  python3 /opt/workflow-runtime/safe_vd.py /workspace/tables/candidates.tsv /workspace/tables/pilot_qc.tsv
  sleep 1
done
exec sleep infinity
