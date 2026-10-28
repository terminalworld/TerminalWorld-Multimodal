#!/bin/sh
trap '' INT TSTP
while true; do
  moltui /opt/science/system.molden
  sleep 1
done
exec sleep infinity
