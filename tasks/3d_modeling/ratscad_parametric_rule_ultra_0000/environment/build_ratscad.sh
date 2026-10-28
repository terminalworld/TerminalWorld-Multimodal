#!/usr/bin/env bash
# Rebuild the vendored `ratscad` binary reproducibly.
#
# Upstream ratscad renders its 3D preview through the Ratty terminal
# emulator (GPU/Bevy), which our xterm cannot host.  The patch replaces the
# preview with a software rasteriser that emits Sixel (the `termview`
# renderer, vendored under vendor/termview with the TerminalWorld-MM edge-line
# and Sixel fixes), removes the OpenSCAD auto-download (the binary uses the
# system openscad via OPENSCAD_BIN), and adds a view-only mode
# (`ratscad --view body.stl [cap.stl]`) plus a workspace-file argument.
#
#   environment/build_ratscad.sh [output-path]
#
# Requires docker.  Prints the sha256 of the result, which must equal
# environment/ratscad.sha256.
set -euo pipefail

UPSTREAM="https://github.com/qewer33/ratscad"
COMMIT="ad340b804d6f042be1901942ab52029fe3dbc35b"
RUST_IMAGE="rust:1.98.1-bookworm"

here="$(cd "$(dirname "$0")" && pwd)"
out="${1:-$here/ratscad}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

git clone --quiet "$UPSTREAM" "$work/ratscad"
git -C "$work/ratscad" checkout --quiet "$COMMIT"
git -C "$work/ratscad" apply --index "$here/ratscad-tw-mm.patch"

docker run --rm -v "$work/ratscad:/src" -w /src "$RUST_IMAGE" cargo build --release
install -m 0755 "$work/ratscad/target/release/ratscad" "$out"
sha256sum "$out"
