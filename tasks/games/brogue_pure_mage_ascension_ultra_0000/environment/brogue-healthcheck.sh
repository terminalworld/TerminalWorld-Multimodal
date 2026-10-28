#!/usr/bin/env bash
set -euo pipefail

pid="$(pgrep -x brogue | head -n 1)"
size="$(stty size < "/proc/$pid/fd/0")"
test "$size" = "34 100"
