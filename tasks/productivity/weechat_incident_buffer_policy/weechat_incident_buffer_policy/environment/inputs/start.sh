#!/bin/sh
set -eu
exec weechat -a -d /workspace/weechat \
  -r '/set weechat.notify.irc.opsnet.#social all;/set logger.level.irc.opsnet.#social 9;/set weechat.look.buffer_time_format "%H:%M:%S";/save'
