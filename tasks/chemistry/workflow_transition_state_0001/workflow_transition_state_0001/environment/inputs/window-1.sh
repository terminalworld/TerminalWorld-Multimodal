#!/bin/sh
trap '' INT TSTP
while true; do
  moltui /opt/science/TS1.molden
  sleep 1
done
exec sleep infinity
