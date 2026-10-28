#!/bin/sh
trap '' INT TSTP
while true; do
  termal /opt/science/alignment.fasta
  sleep 1
done
exec sleep infinity
