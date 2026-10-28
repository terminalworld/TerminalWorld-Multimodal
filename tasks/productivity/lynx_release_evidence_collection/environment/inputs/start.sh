#!/bin/sh
set -eu
export HOME=/workspace
exec lynx -cfg=/workspace/lynx.cfg file:///workspace/site/index.html
