#!/bin/sh
trap '' INT TSTP
while true; do
  python3 /opt/workflow-runtime/safe_vd.py /workspace/tables/prediction_qc.tsv /workspace/tables/predictions.tsv
  sleep 1
done
exec sleep infinity
