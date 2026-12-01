# FINDING-250: a ~3 s transient outage permanently drops ladder events (DLQ + offset commit, no replay)

**Severity:** high (silent, permanent loss of ladder facts → wrong worker status; I8)
**Clause:** behavior.md §7 ("All consumers are idempotent … at-least-once"), §9 (at-least-once delivery);
invariants.md I8 (ladder correctness), I2/I7 spirit; SPEC "correct under retries", "never lose data".

## Code
- `corpus/events/consumer.py` `ConsumerRunner._handle` (lines ~95-113): a handler exception is retried
  `max_failures=5` times with sleeps `min(0.2*2**a, 5)` = 0.2+0.4+0.8+1.6 = **3.0 s total**, then the message
  is sent to `{prefix}-dlq` and treated as handled; `run_forever` then **commits the offset** (line ~141).
- `corpus/cli.py:128` wires the ladder as `ConsumerRunner("identity-ladder", ladder.handle_event, cfg)` with the
  defaults. handoff/events.md: "No DLQ replay tool."
- `corpus/identity/ladder.py:176` comment assumes the opposite: "Shard errors propagate: the consumer
  redelivers the event later (at-least-once)".

## Interleaving → wrong outcome
1. Identity Postgres restarts (or shard-N is down, or a bucket is fenced past the router's 7 s budget so
   `with_bucket` raises `Unavailable`) for > ~3 s plus handler time.
2. The ladder consumer is processing `DisputeResolved{kind=review_rejected, resolution=reject}` for worker W.
   `_apply` raises (connection refused / `Unavailable`) 5 times → message dead-lettered → offset committed.
3. Outage ends. The event is never applied: no `check_fail` score_event, W stays `standard` (never goes to
   probation, no probation saga, none of W's past work is rechecked). Same for `GoldScored` (trial never
   completes or a failed trial is not recorded), `ReviewRecorded{is_recheck}` (a saga's passed+failed never
   reaches `queued` → saga waits forever), `WorkApproved` for a cut_off worker (ruling #13 recheck never queued).
   Messages are handled serially at ~3 s each while the dependency is down, so every message attempted
   during the outage (roughly one per 3 s of outage, more if the handler fails fast) is dropped the same way.

## Reproduction
Ran: `pytest corpus/events/tests/test_consumers.py -k dlq_after` → passes; that test itself proves the
mechanism (a failing message is dead-lettered after 5 attempts, offsets are committed, and a restarted
consumer of the same group never sees it again). Combined with the ladder wiring above, any transient
dependency outage longer than ~3 s turns into a lost ladder fact. Not run end-to-end against the ladder.

## Fix direction
For effect-bearing consumers (ladder at least; also admin-readmodel) distinguish *transient* errors
(connection errors, `Unavailable`, `WrongShard`, OpenSearch 5xx) from *poison* ones: on transient errors
retry indefinitely with capped backoff (do not commit; pause the partition), and DLQ only on
deterministic errors (decode/validation). Provide a DLQ replay command, and make the invariant checker
fail if the DLQ is non-empty.


## Fixed in ecf54c4
ConsumerRunner classifies transient vs poison failures; transient ones retry forever without committing the offset or dead-lettering. `python -m corpus.events dlq-replay` added. Regression tests in corpus/events/tests/test_consumers.py.
