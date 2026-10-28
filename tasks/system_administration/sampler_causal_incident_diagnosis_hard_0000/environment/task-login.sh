#!/usr/bin/env bash
set -u

session="sampler-task"

while true; do
  tmux kill-session -t "$session" 2>/dev/null || true
  tmux new-session -d -s "$session" -n monitor /usr/local/bin/start-sampler.sh
  tmux new-window -t "$session":1 -n feedback \
    "/opt/task/feedback_form.py /opt/task/feedback_spec.json /app/feedback.json"
  tmux set-option -t "$session" status on
  tmux set-option -t "$session" status-style 'bg=colour236,fg=colour255'
  tmux set-option -t "$session" window-status-current-style 'bg=colour39,fg=colour16,bold'
  tmux select-window -t "$session":0
  tmux attach-session -t "$session"
  printf '\nTask session detached; restoring it...\n'
  sleep 1
done
