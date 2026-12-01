# FINDING-300: API pod scale-down (HPA or pod delete) returns 502 to in-flight/keep-alive requests

**Severity:** medium (availability; breaks experiment B's "0 errors" while pods scale down). No data
loss: the affected writes are either not applied or applied-and-idempotent, but the client sees a
non-retryable-looking 502 (the harness, like a naive client, retries only 503/connection errors).
**Clause:** SPEC "FastAPI services … keep no state of their own, so new copies can be added at any time"
+ experiment B "0 errors"; behavior.md §11 (every retryable failure is 503 + Retry-After).
**Component:** `deploy/k3d/manifests/api.yaml` (owner: infra) — no `preStop` drain, no
`terminationGracePeriodSeconds` tuning, uvicorn not told to finish keep-alive connections before exit.

## Observed
Experiment A run `stress/results/A/20261130T154309Z` (1 shard, HPA min 6 / max 8, 40 locust users,
~440 req/s): the HPA scaled `cpx-api` 8 → 6 at 15:43:33Z ("All metrics below target"); in that same
second the client got **22 × HTTP 502** from Traefik across claim/submit/decide/submit_double_b
(`locust_failures.csv`, `timeseries.csv` err_by_code `{"502": 22}`). No pod restarted. The
`kubectl get events` stream shows `Killing … Stopping container api` for the two removed pods at
exactly that time.

## Why
On SIGTERM uvicorn closes its listener and idle keep-alive connections immediately, while Traefik
still has the pod in its endpoint list for up to a few seconds (endpoint propagation) and reuses
pooled keep-alive connections → `502 Bad Gateway`.

## Repro
```
export KUBECONFIG=/tmp/cpx-kubeconfig
kubectl patch hpa cpx-api -p '{"spec":{"minReplicas":6,"maxReplicas":8}}'
kubectl scale deploy/cpx-api --replicas=8        # or let the HPA scale up under load
PYTHONPATH=$PWD .venv/bin/python -m stress.run_experiment E --base-url http://127.0.0.1:16880 \
   --processes 4 --users 40 --duration 120 &
sleep 40; kubectl delete pod $(kubectl get pods -l app=cpx-api -o name | head -2 | xargs -n1 basename)
# -> err_by_code {"502": N} in the run's timeseries.csv
```

## Expected
Scale-down is invisible to clients: `preStop: sleep 5` (or equivalent) so the endpoint is removed
before the process stops, `terminationGracePeriodSeconds` ≥ drain time, and/or Traefik retry
middleware for idempotent requests (all mutating routes here carry an Idempotency-Key, so a proxy
retry is safe). Alternatively the client contract should list 502 as retryable with the same key.

## Second trigger: spontaneous 502 with no pod change (keep-alive race)
Sustain run `stress/results/F/20261130T155620Z` (6 pods pinned min=max=6, no rollout, no restarts, 297 s at
50 users, ~424 req/s): **1 × 502** at 16:00:38Z with no pod/endpoint event. Consistent with the classic
proxy keep-alive race: uvicorn's default `timeout_keep_alive=5 s` is shorter than Traefik's idle
backend-connection timeout (90 s), so Traefik occasionally reuses a connection that uvicorn has just
closed. Rate observed: 1 in ~126k requests. Fix: uvicorn `--timeout-keep-alive` > proxy idle timeout
(e.g. 120 s) or a Traefik `serversTransport` with `idleConnTimeout` < 5 s, plus proxy retry of idempotent requests.

## Third data point: experiment B run 1 (`stress/results/B/20261130T161407Z`, HPA 1..8)
17 unexpected errors in 1,556 s, 16 of them within ±5 s of an API pod-count change: 13×502, 1×504 (claim),
2×conn (claim, submit) and 1×409 on a `submit` at 16:36:23Z during the 8→3 scale-down (most likely the
retry-with-same-key of a submit whose first attempt died with its pod and was not applied, arriving after the
6 s lease expired → LEASE_EXPIRED; the harness does not log the error code). Checker on this run: 0 violations,
so no acknowledged write was lost or duplicated — the cost is client-visible errors, not data.
