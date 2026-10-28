#!/bin/sh
trap '' INT TSTP
while true; do
  termal /opt/science/motifs.fasta
  sleep 1
done
exec sleep infinity
