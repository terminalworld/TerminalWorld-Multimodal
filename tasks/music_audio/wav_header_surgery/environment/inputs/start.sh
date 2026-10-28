#!/bin/dash
# Keep-alive launcher (pack convention): run the app in the foreground,
# then hold the container open so hidden verification can still exec.
# The shebang is /bin/dash because /bin/sh is a disabled stub at runtime.
cd /workspace
bvi broadcast.wav
exec sleep infinity
