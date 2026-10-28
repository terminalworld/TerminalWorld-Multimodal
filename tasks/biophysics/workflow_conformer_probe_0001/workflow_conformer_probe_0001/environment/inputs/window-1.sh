#!/bin/sh
trap '' INT TSTP
while true; do
  while [ "$(stty size | cut -d " " -f1)" -lt 89 ]; do sleep 0.1; done
  StrucTTY /opt/science/structure-a.pdb -fst /opt/science/structure-b.pdb -fsr /opt/science/alignment.m8 -m align
  sleep 1
done
exec sleep infinity
