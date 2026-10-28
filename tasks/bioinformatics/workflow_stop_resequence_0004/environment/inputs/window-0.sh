#!/bin/sh
trap '' INT TSTP
while true; do
  python3 /opt/workflow-runtime/safe_vd.py /workspace/tables/amplicon_qc.tsv /workspace/tables/amplicons.tsv
  sleep 1
done
exec sleep infinity
