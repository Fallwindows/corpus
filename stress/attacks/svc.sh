#!/bin/bash
# Host-side service manager for the breaker. Records every PID it starts in
# stress/results/breaker_pids.txt ("name pid") and only ever stops PIDs listed there.
#   svc.sh start <name> <logfile> -- <cmd...>
#   svc.sh stop <name>           (SIGTERM, wait up to 20 s, then SIGKILL that PID only)
#   svc.sh status
set -u
REPO=<repo>
PIDS=$REPO/stress/results/breaker_pids.txt
touch "$PIDS"
cmd=$1; shift
case "$cmd" in
  start)
    name=$1; log=$2; shift 3
    cd "$REPO"
    PYTHONPATH=$REPO nohup "$@" >>"$log" 2>&1 &
    pid=$!
    echo "$name $pid" >>"$PIDS"
    echo "started $name pid=$pid"
    ;;
  stop)
    name=$1
    for pid in $(awk -v n="$name" '$1==n {print $2}' "$PIDS"); do
      if kill -0 "$pid" 2>/dev/null; then
        kill -TERM "$pid"
        for i in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
        kill -0 "$pid" 2>/dev/null && kill -KILL "$pid"
        echo "stopped $name pid=$pid"
      fi
    done
    awk -v n="$name" '$1!=n' "$PIDS" >"$PIDS.tmp" && mv "$PIDS.tmp" "$PIDS"
    ;;
  status)
    while read -r name pid; do
      [ -z "$name" ] && continue
      if kill -0 "$pid" 2>/dev/null; then s=alive; else s=dead; fi
      echo "$name $pid $s"
    done <"$PIDS"
    ;;
esac
