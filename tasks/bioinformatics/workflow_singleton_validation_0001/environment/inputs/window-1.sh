#!/bin/sh
trap '' INT TSTP
while true; do
  while [ "$(stty size | cut -d " " -f1)" -lt 89 ]; do sleep 0.1; done
  termal /opt/science/alignment.fasta
  sleep 1
done
exec sleep infinity
