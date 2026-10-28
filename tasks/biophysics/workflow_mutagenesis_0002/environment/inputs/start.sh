#!/bin/sh
set -eu
stty susp undef
tmux -L workflow -f /opt/workflow-runtime/tmux.conf new-session -d -x 132 -y 89 -s main -n tables "sh /opt/task/window-0.sh"
tmux -L workflow -f /opt/workflow-runtime/tmux.conf new-window -d -t main:1 -n alignment "sh /opt/task/window-1.sh"
tmux -L workflow -f /opt/workflow-runtime/tmux.conf new-window -d -t main:2 -n interface "sh /opt/task/window-2.sh"
tmux -L workflow select-window -t main:0
tmux -L workflow attach-session -t main || true
exec sleep infinity
