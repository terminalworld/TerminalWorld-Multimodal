#!/bin/sh
# Wait out the asynchronous docker --tty resize before starting the viewer,
# so the first render happens at the manifest geometry.
i=0
while [ "$(stty size < /dev/tty | cut -d ' ' -f1)" -lt 89 ] && [ "$i" -lt 50 ]; do
    sleep 0.2
    i=$((i + 1))
done
exec pvtui /opt/task/private/scene.vtp -i -t braille
