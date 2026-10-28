#!/bin/sh
trap '' INT TSTP
while true; do
  while [ "$(stty size | cut -d " " -f1)" -lt 89 ]; do sleep 0.1; done
  pvtui-workflow /opt/science/scene.vtp -i -t braille
  sleep 1
done
exec sleep infinity
