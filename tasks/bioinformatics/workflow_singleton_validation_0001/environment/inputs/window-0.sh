#!/bin/sh
trap '' INT TSTP
while true; do
  python3 /opt/workflow-runtime/safe_vd.py /workspace/tables/read_qc.tsv /workspace/tables/samples.tsv
  sleep 1
done
exec sleep infinity
