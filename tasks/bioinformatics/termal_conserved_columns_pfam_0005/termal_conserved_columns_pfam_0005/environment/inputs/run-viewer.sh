#!/bin/sh
i=0
while [ "$(stty size < /dev/tty | cut -d ' ' -f1)" -lt 89 ] && [ "$i" -lt 50 ]; do sleep 0.2; i=$((i+1)); done
exec termal /opt/task/private/alignment.fasta
