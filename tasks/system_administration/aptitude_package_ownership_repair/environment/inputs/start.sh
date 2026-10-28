#!/bin/sh
set -eu
cp /workspace/state-root/var/lib/aptitude/pkgstates /var/lib/aptitude/pkgstates
fakeroot -- aptitude \
  -o Dir=/workspace/state-root \
  -o Dir::State::status=/workspace/state-root/var/lib/dpkg/status \
  -o APT::Sandbox::User=root \
  -o Aptitude::Delete-Unused=false
cp /var/lib/aptitude/pkgstates /workspace/state-root/var/lib/aptitude/pkgstates
exec tail -f /dev/null
