#!/bin/sh
i=0
while [ "$(stty size < /dev/tty | cut -d ' ' -f1)" -lt 39 ] && [ "$i" -lt 50 ]; do sleep 0.2; i=$((i+1)); done
exec astroterm -a 38.78 -o 0 -d 2026-01-03T12:45:00 -m -c -C --label-thresh 2.0 -s 0
