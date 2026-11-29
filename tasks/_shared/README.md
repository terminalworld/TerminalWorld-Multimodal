# Shared images

Task builds pull three pinned images from the GitHub Container Registry
(`ghcr.io/terminalworld`). Docker fetches them automatically the first time a
task that needs them is built; nothing has to be loaded by hand. Every
reference is pinned by manifest digest, so the registry cannot substitute
different content.

| Image | Used by | Reference |
|---|---|---|
| `tw-mm-workflow-base` | 27 `workflow_*` tasks (`FROM`) | `ghcr.io/terminalworld/tw-mm-workflow-base@sha256:4966ec1327d8d5fbed9fcf6a4752d94648ddc377f485953e519ead19dc0dcf2c` |
| `tw-mm-workflow-extended` | 10 `workflow_*` tasks (`FROM`) | `ghcr.io/terminalworld/tw-mm-workflow-extended@sha256:0fea36f359de30f7b20a088eb6d2be46ef1a28bf53aaee97ebd7cc720a33c08e` |
| `tw-mm-vendor` | 66 tasks (`COPY --from`) | `ghcr.io/terminalworld/tw-mm-vendor@sha256:e677b40c131b1b665f7b4f20c6b7e0c253be780755813cdb2e38c80e3fed7ac3` |

Each image also carries the tag `v1.0`.

## Workflow base images

The two workflow images are the frozen runtimes the workflow tasks were
evaluated against; each task's `environment/runtime-lock.json` records the
pinned binaries and Python packages inside them. `tw-mm-workflow-base` holds
termal, ProteinView, StrucTTY, uterm, AsciiMol, molTUI, VisiData and
samtools; `tw-mm-workflow-extended` adds salti and PyVista TUI on top of it,
so the two share their first 13 layers.

The images were not rebuilt. The only difference from the evaluated images is
that the Python bytecode cache `/opt/workflow-runtime/__pycache__` (two `.pyc`
files) was removed from the layer that installs the workflow runtime. The
images set `PYTHONDONTWRITEBYTECODE=1` and the sources beside the cache are
unchanged; every other layer is byte-identical. The image IDs (config
digests) are:

- `tw-mm-workflow-base`: `sha256:fe6e9fee4bbe292585ac8e471461dbe1203d0c2e491d78009a24553637fd89bb`
- `tw-mm-workflow-extended`: `sha256:a51fe64e6597e81bf40670f97dba4bbcf8412223bf05313290aa56023e1eb90d`

## Vendor image

`tw-mm-vendor` is a `FROM scratch` image that holds the third-party artifacts
under `/vendor/`. Where a task Dockerfile pins its artifact by SHA-256 (vcad,
ratscad, ttymap, termshark, sampler), the check is unchanged, so a build fails
rather than run with a different file. The ascii-patrol source archive had the
owner names in its tar headers cleared; its file contents, modes, timestamps
and numeric owners are unchanged.

| File | SHA-256 | Origin |
|---|---|---|
| `vcad` | `7192271ebeb1d0d0123bf651a6ee47596d0d89ad024f31e746e17fdef0ad85b2` | `github.com/ecto/vcad` at `eba7a2e6a89ff06801776fbc599d5c8a64036168` plus `environment/vcad-tw-mm.patch`, built by `environment/build_vcad.sh` |
| `ratscad` | `21a7bddf7189cf559102ae806e05567f5e0abae6b191d9957a581457ceb03f89` | `github.com/qewer33/ratscad` at `ad340b804d6f042be1901942ab52029fe3dbc35b` plus `environment/ratscad-tw-mm.patch`, built by `environment/build_ratscad.sh` |
| `ttymap-e198d32-src.tar.gz` | `99aebe68dc16deb3208b3afd101793f29f0dedde8b9eeb531eb569e9e35605be` | `git archive` of `github.com/Kohei-Wada/ttymap` at `e198d3255237a4e51f380583444c6058a3abe078` (v0.3.0), `gzip -n` |
| `ttymap-e198d32-linux-amd64` | `12e6e807653fefb50a98b0cea4e5139d028d94127e3839b61e74ef38353a46f3` | `cargo build --release --locked -p ttymap-app` from that archive, rustc 1.88.0 |
| `termshark_2.4.0_linux_x64.tar.gz` | `a28b2ab534ba8bf2297bbe9846281e62aa0010832b75773369e0d48912acef74` | GitHub release asset of `gcla/termshark` v2.4.0 |
| `sampler-1.1.0-linux-amd64` | `16ebaa71be225d98801cfed6fcfca466002f604a2354a333029ba280c11601b4` | GitHub release asset of `sqshq/sampler` v1.1.0 |
| `ascii-patrol-bd3bd7c.tar.gz` | `c6f98a43105397222e623e98253ff65ae80894db1ce27319e9a1571fb4f696bd` | source of `github.com/msokalski/ascii-patrol` at `bd3bd7c4eebddc90c3aa793b14b4a9ff11b2637c` |
| `textual-paint-d61de64.tar.gz` | `9acbf0de75d61e7d85d18929dc0360aadc327d105b32c50a25912e215b39781a` | source of `github.com/1j01/textual-paint` at `d61de649a6a3a660d2b024e4259d99acbd45116b` |
| `durdraw-cf63d744.tar.gz` | `15415a1a8a7d2c4a383ec565f28c4d60cb27d52c5d521e4c5e0caf16bda53f86` | source of `github.com/cmang/durdraw` at `cf63d7445c00c5db1ee2dd28df8325649045b803` |

To keep a copy for offline use, pull the three references above and
`docker image save` them; a later build on that machine uses the local copies.
