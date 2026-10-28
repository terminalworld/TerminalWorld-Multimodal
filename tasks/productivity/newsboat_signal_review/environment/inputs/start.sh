#!/bin/sh
set -eu
newsboat -c /workspace/cache.db -u /workspace/urls -C /workspace/config -x reload >/dev/null
sqlite3 /workspace/cache.db "update rss_item set unread=0, flags='c' where title='Capacity warning'; update rss_item set flags='s' where title='Security patch advisory draft'; update rss_item set unread=0 where title='Office menu';"
exec newsboat -c /workspace/cache.db -u /workspace/urls -C /workspace/config
