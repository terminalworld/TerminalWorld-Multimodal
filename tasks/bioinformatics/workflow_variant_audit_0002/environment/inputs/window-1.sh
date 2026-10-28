#!/bin/sh
trap '' INT TSTP
while true; do
  samtools tview -p chrPilot:150 /opt/science/case.bam /opt/science/reference.fa
  sleep 1
done
exec sleep infinity
