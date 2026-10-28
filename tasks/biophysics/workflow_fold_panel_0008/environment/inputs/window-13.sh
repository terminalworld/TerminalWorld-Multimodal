#!/bin/sh
trap '' INT TSTP
while true; do
  proteinview /opt/science/protein-13.pdb --render braille
  sleep 1
done
exec sleep infinity
