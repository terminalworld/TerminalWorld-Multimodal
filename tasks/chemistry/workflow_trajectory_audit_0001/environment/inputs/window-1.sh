#!/bin/sh
trap '' INT TSTP
while true; do
  python3 /opt/task/asciimol_fit.py /opt/science/trajectory.xyz
  sleep 1
done
exec sleep infinity
