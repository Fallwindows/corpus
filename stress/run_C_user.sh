#!/bin/zsh
# Experiment C on the ~17.1M-asset / ~51.3M-task shard (≈86 % of the PB-sized metadata target; decisions #40).
# Run by the USER (diskguard cap overrides: user said "you can go up to 10 tb").
#   (a) build the deferred secondary indexes + ANALYZE (no VACUUM) on shard-0
#   (b) wait for the breaker's redeploy marker
#   (c) A-shaped ramp + 5-min hold, same args as the epoch-C baseline, on seed-project-0 (lease 6 s, its own seeded backlog)
#   (d) final diskguard status
# No clear-pause, no other cap changes. 304/305 live kill check is NOT included: it needs >= 2 shards and only
# shard-0 exists (creating a second shard would mean moving buckets of a 57 GB shard — not cheap).
set -e
setopt pipefail
REPO=<repo>
cd $REPO
LOG=$REPO/stress/results/C/run_C_user.log
PY=$REPO/.venv/bin/python
export PYTHONPATH=$REPO
export KUBECONFIG=/tmp/cpx-kubeconfig
export CORPUS_DG_SOFT_BYTES=9.5e12
export CORPUS_DG_HARD_BYTES=9.9e12
PROJECT=61bb799b-ff94-b671-f8f3-b1820d6fe903   # seed-project-0 (md5('cpx-project-0')), lease_seconds set to 6

{
  echo "=== start $(date -u +%FT%TZ)"
  $PY -m stress.diskguard status | grep -E 'cumulative|free_bytes|verdict'

  echo "=== (a) index build + ANALYZE"
  $PY -m stress.diskguard run --phase seed-finalize -- \
      $PY -m stress.attacks.seed_finalize --shards postgresql://corpus:corpus@127.0.0.1:16540/corpus
  $PY -m stress.diskguard status | grep -E 'cumulative|free_bytes|verdict'

  echo "=== (b) waiting for stress/results/C/REDEPLOY_DONE"
  while [ ! -f $REPO/stress/results/C/REDEPLOY_DONE ]; do sleep 10; done
  cat $REPO/stress/results/C/REDEPLOY_DONE

  echo "=== (c) warm-up 30 s (not measured)"
  $PY -m stress.run_experiment F --base-url http://127.0.0.1:16880 --project $PROJECT --processes 4 --users 40 --duration 30 || echo "warm-up exit $? (continuing)"

  echo "=== (c) C ramp (same args as epoch-C base ramp)"
  $PY -m stress.run_experiment A --base-url http://127.0.0.1:16880 --project $PROJECT --processes 4 \
      --start-users 40 --step-users 20 --step-s 30 --max-steps 30 || echo "ramp exit $? (continuing; locust exits non-zero if any request failed)"
  echo "ramp $(ls -td $REPO/stress/results/A/*/ | head -1)" >> $REPO/stress/results/C/C_runs.txt

  echo "=== (c) C hold (same args as epoch-C base hold)"
  $PY -m stress.run_experiment F --base-url http://127.0.0.1:16880 --project $PROJECT --processes 4 \
      --users 50 --duration 300 || echo "hold exit $? (continuing)"
  echo "hold $(ls -td $REPO/stress/results/F/*/ | head -1)" >> $REPO/stress/results/C/C_runs.txt

  echo "=== (d) done $(date -u +%FT%TZ)"
  $PY -m stress.diskguard status | grep -E 'cumulative|free_bytes|verdict'
} 2>&1 | tee -a $LOG
