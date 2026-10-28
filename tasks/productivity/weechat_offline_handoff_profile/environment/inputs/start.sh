#!/bin/sh
set -eu
exec weechat -a -d /workspace/weechat \
  -r '/server add archive archive.invalid/6697 -tls;/set irc.server.archive.ssl on;/set irc.server.archive.autoconnect off;/set irc.server.archive.nicks archivist;/save'
