#!/bin/sh
set -eu

cd /workspace/repo
git init -q -b main
git config user.name "TUI Benchmark"
git config user.email "tui@example.invalid"
git add .
git commit -qm "baseline"
