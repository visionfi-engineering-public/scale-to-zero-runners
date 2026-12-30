#!/usr/bin/env bash
# GitHub's runner calls this before a job's first step. If it fails, the job fails.
# The trusted machines take only pushes to main.
set -euo pipefail
if [ "$TIER" = trusted ] && [ "$GITHUB_EVENT_NAME $GITHUB_REF" != "push refs/heads/main" ]; then
  echo "::error::Only code on main may run here (this is $GITHUB_EVENT_NAME on $GITHUB_REF)."
  sleep 3  # shows the message to anyone watching; GitHub doesn't keep it after the kill below
  # Failing isn't enough: a step marked "if: always()" would still run. So stop the
  # process that runs the job's steps. If it can't be found, stop the whole container.
  pid=$$
  while [ "$pid" -gt 1 ]; do
    pid=$(awk '/^PPid:/ {print $2}' "/proc/$pid/status" 2>/dev/null) || pid=1
    if [ "$(cat "/proc/$pid/comm" 2>/dev/null)" = Runner.Worker ]; then kill -KILL "$pid"; exit 1; fi
  done
  if [ -e /run/.containerenv ]; then kill -KILL -1; fi  # never on your own computer
  exit 1
fi
