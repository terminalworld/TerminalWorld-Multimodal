#!/bin/sh
trap '' INT TSTP
while true; do
  uterm --no-color --render ascii -r 0.25 --box -10,-2,40,46 /opt/science/model.nc
  sleep 1
done
exec sleep infinity
