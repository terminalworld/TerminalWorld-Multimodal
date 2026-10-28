#!/bin/sh
trap '' INT TSTP
while true; do
  StrucTTY /opt/science/query.pdb -fst /opt/science/hits/H3.pdb -fsr /opt/science/H3.m8 -m align-fs
  sleep 1
done
exec sleep infinity
