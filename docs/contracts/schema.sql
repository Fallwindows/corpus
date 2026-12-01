-- =====================================================================================
-- Corpus platform — database contract (FROZEN; changes only through the orchestrator)
-- Two schemas live here:
--   PART 1: SHARD schema   — applied to every shard (Aurora PG / local Postgres 16).
--   PART 2: IDENTITY schema — applied to the single global identity database.
-- Applied by corpus.common.migrate (owned by orchestrator) in this order.
-- Conventions:
--   * Every row that lives on a shard carries `bucket` (0..4095) so the rebalancer can move
--     a bucket's rows between shards with a WHERE bucket = $1.
--   * Every bucketed table carries `mod_seq`, set by trigger from the shard-local sequence
--     `corpus_mod_seq` on INSERT and UPDATE. The rebalancer copies "rows changed since
--     watermark" using it.
--   * Append-only tables reject UPDATE/DELETE unless the transaction has set
--     `SET LOCAL corpus.maintenance = 'on'` (used ONLY by the rebalancer to delete a
--     migrated bucket from the source shard and to upsert into the target shard).
--   * Times are timestamptz, produced by the database (now()) — never client clocks.
--   * Trigger errors: SQLSTATE P0001 (raise_exception) = append-only violation;
--     P0002 (asyncpg NoDataFoundError) = illegal task transition / immutable column change.
-- =====================================================================================

-- >>> PART 1: SHARD SCHEMA ------------------------------------------------------------

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE SEQUENCE IF NOT EXISTS corpus_mod_seq;

CREATE OR REPLACE FUNCTION corpus_set_mod_seq() RETURNS trigger AS $$
BEGIN
  NEW.mod_seq := nextval('corpus_mod_seq');
  RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION corpus_append_only() RETURNS trigger AS $$
BEGIN
  IF current_setting('corpus.maintenance', true) = 'on' THEN
    RETURN COALESCE(NEW, OLD);
  END IF;
  RAISE EXCEPTION 'append-only table %: % not allowed', TG_TABLE_NAME, TG_OP
    USING ERRCODE = 'P0001';
END $$ LANGUAGE plpgsql;

-- Which buckets this shard currently owns, and whether writes are allowed.
--   active   : reads + writes allowed
--   fenced   : migration in final phase; writes must fail with WRONG_SHARD (retryable)
--   incoming : rows being copied in; not yet routable; writes must fail
-- A bucket absent from this table is NOT owned here -> WRONG_SHARD.
-- EVERY write transaction on a bucketed row MUST first run
--   SELECT state FROM owned_buckets WHERE bucket = $1 FOR SHARE
-- and abort with WRONG_SHARD unless state = 'active'. The rebalancer takes
-- FOR UPDATE on the same row to fence, which waits for in-flight writers to finish.
CREATE TABLE IF NOT EXISTS owned_buckets (
  bucket      int PRIMARY KEY CHECK (bucket BETWEEN 0 AND 4095),
  state       text NOT NULL CHECK (state IN ('active','fenced','incoming')),
  epoch       bigint NOT NULL,           -- equals bucket_shard_map.epoch when state='active'
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS assets (
  asset_id     uuid PRIMARY KEY,
  sha256       text NOT NULL,            -- lowercase hex, 64 chars
  bucket       int  NOT NULL CHECK (bucket BETWEEN 0 AND 4095),
  project_id   uuid NOT NULL,
  s3_key       text NOT NULL,
  media_type   text NOT NULL CHECK (media_type IN ('image','video','document','other')),
  bytes        bigint NOT NULL CHECK (bytes >= 0),
  width        int,
  height       int,
  duration_ms  int,
  renditions   jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {"thumb": "s3key", "hls_360": "...", ...}
  gold_answer  jsonb,                    -- non-null => this asset is a gold (trial) item
  created_at   timestamptz NOT NULL DEFAULT now(),
  mod_seq      bigint NOT NULL DEFAULT 0,
  UNIQUE (project_id, sha256)            -- ingest idempotency: same file, same project = one asset
);
CREATE INDEX IF NOT EXISTS assets_bucket_idx ON assets (bucket, mod_seq);
CREATE TRIGGER assets_mod_seq BEFORE INSERT OR UPDATE ON assets
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();

-- Task kinds:
--   label        : first labeling of an asset
--   double_label : blind second labeling (10% sample); parent_task_id = the label task
--   gold         : trial task on a gold asset; scored against assets.gold_answer
--   review       : spot-check review of a label; parent_task_id = the label/double_label task
--   recheck      : probation / cut-off re-review; parent_task_id = the task being rechecked
-- Task states (see ALLOWED TRANSITIONS below):
--   queued -> leased -> submitted -> {approved | in_review | in_consensus | disputed | rejected}
--   leased -> queued (lease expired / released)
--   in_review -> approved | disputed        (review decision; reject => disputed for admin)
--   in_consensus -> approved | disputed     (double-label comparison)
--   disputed -> approved | rejected         (admin decision)
--   approved -> recheck_pending -> approved | disputed   (recheck saga)
--   any non-terminal -> cancelled           (admin / ops only)
CREATE TABLE IF NOT EXISTS tasks (
  task_id           uuid PRIMARY KEY,
  bucket            int  NOT NULL CHECK (bucket BETWEEN 0 AND 4095),
  asset_id          uuid NOT NULL REFERENCES assets(asset_id),
  project_id        uuid NOT NULL,
  kind              text NOT NULL CHECK (kind IN ('label','double_label','gold','review','recheck')),
  state             text NOT NULL CHECK (state IN ('queued','leased','submitted','in_review',
                      'in_consensus','disputed','approved','rejected','recheck_pending','cancelled')),
  parent_task_id    uuid REFERENCES tasks(task_id),
  -- Fencing token. Incremented on EVERY lease grant. A submit must present the token it was
  -- granted; any other value => LEASE_MISMATCH.
  lease_version     bigint NOT NULL DEFAULT 0,
  leased_by         uuid,
  lease_expires_at  timestamptz,
  -- Workers who may never claim this task (the original labeler for double_label / review /
  -- recheck). Claim filters on it; submit re-checks it; reviews/consensus CHECKs back it up.
  excluded_workers  uuid[] NOT NULL DEFAULT '{}',
  priority          int NOT NULL DEFAULT 0,      -- higher first
  -- Gold (trial) tasks are created per trial worker (behavior.md §3a) and only that worker may
  -- claim them. NULL for every other kind.
  assigned_worker   uuid,
  -- Claim pool: which claim query serves this task (index-ordered claim, behavior.md §3).
  pool              text GENERATED ALWAYS AS (CASE WHEN kind IN ('label','double_label') THEN 'label'
                      WHEN kind = 'gold' THEN 'gold' ELSE 'review' END) STORED,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  mod_seq           bigint NOT NULL DEFAULT 0,
  CHECK ((state = 'leased') = (leased_by IS NOT NULL AND lease_expires_at IS NOT NULL)),
  CHECK (kind IN ('label','gold') OR parent_task_id IS NOT NULL),
  CHECK ((kind = 'gold') = (assigned_worker IS NOT NULL))
);
-- Claim path index: queued tasks per project & pool, by priority then age (EXPLAIN-verified:
-- index-ordered, 0.09 ms on 3M rows with the owned_buckets EXISTS filter).
CREATE INDEX IF NOT EXISTS tasks_claim_idx ON tasks (project_id, pool, priority DESC, created_at)
  WHERE state = 'queued' AND pool <> 'gold';
CREATE INDEX IF NOT EXISTS tasks_gold_claim_idx ON tasks (assigned_worker, project_id, created_at)
  WHERE state = 'queued' AND pool = 'gold';
-- A trial worker never gets the same gold asset twice.
CREATE UNIQUE INDEX IF NOT EXISTS tasks_gold_once ON tasks (assigned_worker, asset_id) WHERE kind = 'gold';
CREATE INDEX IF NOT EXISTS assets_gold_idx ON assets (project_id) WHERE gold_answer IS NOT NULL;
-- Expired-lease reclaim / sweeper.
CREATE INDEX IF NOT EXISTS tasks_lease_exp_idx ON tasks (lease_expires_at) WHERE state = 'leased';
CREATE INDEX IF NOT EXISTS tasks_bucket_idx ON tasks (bucket, mod_seq);
CREATE INDEX IF NOT EXISTS tasks_parent_idx ON tasks (parent_task_id);
CREATE INDEX IF NOT EXISTS tasks_asset_idx ON tasks (asset_id);
CREATE TRIGGER tasks_mod_seq BEFORE INSERT OR UPDATE ON tasks
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();

-- State machine enforcement in the database (belt and braces under the application).
CREATE TABLE IF NOT EXISTS task_transitions (
  from_state text NOT NULL,
  to_state   text NOT NULL,
  PRIMARY KEY (from_state, to_state)
);
INSERT INTO task_transitions VALUES
  ('queued','leased'), ('queued','cancelled'),
  ('leased','queued'), ('leased','leased'), ('leased','submitted'), ('leased','cancelled'),
  ('submitted','approved'), ('submitted','in_review'), ('submitted','in_consensus'),
  ('submitted','disputed'), ('submitted','rejected'),
  ('in_review','approved'), ('in_review','disputed'), ('in_review','cancelled'),
  ('in_consensus','approved'), ('in_consensus','disputed'), ('in_consensus','cancelled'),
  ('disputed','approved'), ('disputed','rejected'),
  ('approved','recheck_pending'),
  ('recheck_pending','approved'), ('recheck_pending','disputed')
ON CONFLICT DO NOTHING;
-- ('leased','leased') = re-lease of an EXPIRED lease to a new worker (lease_version bumps).

CREATE OR REPLACE FUNCTION corpus_check_task_transition() RETURNS trigger AS $$
BEGIN
  IF current_setting('corpus.maintenance', true) = 'on' THEN
    RETURN NEW;
  END IF;
  IF NEW.state IS DISTINCT FROM OLD.state OR NEW.state = 'leased' AND NEW.lease_version <> OLD.lease_version THEN
    IF NOT EXISTS (SELECT 1 FROM task_transitions
                   WHERE from_state = OLD.state AND to_state = NEW.state) THEN
      RAISE EXCEPTION 'illegal task transition % -> % (task %)', OLD.state, NEW.state, OLD.task_id
        USING ERRCODE = 'P0002';
    END IF;
  END IF;
  IF NEW.lease_version < OLD.lease_version THEN
    RAISE EXCEPTION 'lease_version may not decrease (task %)', OLD.task_id USING ERRCODE = 'P0002';
  END IF;
  IF NEW.bucket <> OLD.bucket OR NEW.asset_id <> OLD.asset_id OR NEW.kind <> OLD.kind THEN
    RAISE EXCEPTION 'immutable task columns changed (task %)', OLD.task_id USING ERRCODE = 'P0002';
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE TRIGGER tasks_transition BEFORE UPDATE ON tasks
  FOR EACH ROW EXECUTE FUNCTION corpus_check_task_transition();

-- Lease history (append-only audit). The CURRENT lease lives on tasks.
CREATE TABLE IF NOT EXISTS leases (
  task_id      uuid NOT NULL REFERENCES tasks(task_id),
  lease_version bigint NOT NULL,
  bucket       int  NOT NULL,
  worker_id    uuid NOT NULL,
  granted_at   timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL,
  mod_seq      bigint NOT NULL DEFAULT 0,
  PRIMARY KEY (task_id, lease_version)
);
CREATE INDEX IF NOT EXISTS leases_bucket_idx ON leases (bucket, mod_seq);
CREATE TRIGGER leases_mod_seq BEFORE INSERT OR UPDATE ON leases
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();
CREATE TRIGGER leases_append_only BEFORE UPDATE OR DELETE ON leases
  FOR EACH ROW EXECUTE FUNCTION corpus_append_only();

-- Labels: append-only. Exactly one accepted submission per task (UNIQUE task_id).
CREATE TABLE IF NOT EXISTS label_versions (
  label_id        uuid PRIMARY KEY,
  task_id         uuid NOT NULL UNIQUE REFERENCES tasks(task_id),
  bucket          int  NOT NULL,
  asset_id        uuid NOT NULL REFERENCES assets(asset_id),
  project_id      uuid NOT NULL,
  worker_id       uuid NOT NULL,
  lease_version   bigint NOT NULL,          -- the fencing token the submit presented
  schema_id       text NOT NULL,            -- task-type schema, e.g. "bbox"
  schema_version  int  NOT NULL,
  payload         jsonb NOT NULL,
  idempotency_key text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  mod_seq         bigint NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS label_versions_worker_idx ON label_versions (worker_id, created_at);
CREATE INDEX IF NOT EXISTS label_versions_bucket_idx ON label_versions (bucket, mod_seq);
CREATE INDEX IF NOT EXISTS label_versions_asset_idx ON label_versions (asset_id);
CREATE TRIGGER label_versions_mod_seq BEFORE INSERT OR UPDATE ON label_versions
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();
CREATE TRIGGER label_versions_append_only BEFORE UPDATE OR DELETE ON label_versions
  FOR EACH ROW EXECUTE FUNCTION corpus_append_only();

-- Reviews (spot-check reviews and rechecks). Append-only.
CREATE TABLE IF NOT EXISTS reviews (
  review_id       uuid PRIMARY KEY,
  review_task_id  uuid NOT NULL UNIQUE REFERENCES tasks(task_id),  -- one decision per review task
  reviewed_task_id uuid NOT NULL REFERENCES tasks(task_id),
  label_id        uuid NOT NULL REFERENCES label_versions(label_id),
  bucket          int  NOT NULL,
  reviewer_id     uuid NOT NULL,
  labeler_id      uuid NOT NULL,
  decision        text NOT NULL CHECK (decision IN ('approve','reject')),
  reason          text,
  is_recheck      boolean NOT NULL DEFAULT false,
  idempotency_key text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  mod_seq         bigint NOT NULL DEFAULT 0,
  CHECK (reviewer_id <> labeler_id)                                -- never review your own work
);
CREATE INDEX IF NOT EXISTS reviews_labeler_idx ON reviews (labeler_id, created_at);
CREATE INDEX IF NOT EXISTS reviews_bucket_idx ON reviews (bucket, mod_seq);
CREATE TRIGGER reviews_mod_seq BEFORE INSERT OR UPDATE ON reviews
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();
CREATE TRIGGER reviews_append_only BEFORE UPDATE OR DELETE ON reviews
  FOR EACH ROW EXECUTE FUNCTION corpus_append_only();

-- Blind double-label pairs. Append-only. Comparison happens in the SAME transaction as the
-- second submit (both tasks share the asset, hence the bucket, hence the shard).
CREATE TABLE IF NOT EXISTS consensus_pairs (
  pair_id          uuid PRIMARY KEY,
  bucket           int  NOT NULL,
  asset_id         uuid NOT NULL REFERENCES assets(asset_id),
  first_task_id    uuid NOT NULL UNIQUE REFERENCES tasks(task_id),
  second_task_id   uuid NOT NULL UNIQUE REFERENCES tasks(task_id),
  first_label_id   uuid NOT NULL REFERENCES label_versions(label_id),
  second_label_id  uuid NOT NULL REFERENCES label_versions(label_id),
  first_worker_id  uuid NOT NULL,
  second_worker_id uuid NOT NULL,
  score            double precision NOT NULL CHECK (score BETWEEN 0 AND 1),
  agreed           boolean NOT NULL,
  comparer         text NOT NULL,            -- e.g. "bbox_iou@1"
  created_at       timestamptz NOT NULL DEFAULT now(),
  mod_seq          bigint NOT NULL DEFAULT 0,
  CHECK (first_worker_id <> second_worker_id)                     -- blind pair = two people
);
CREATE INDEX IF NOT EXISTS consensus_pairs_bucket_idx ON consensus_pairs (bucket, mod_seq);
CREATE TRIGGER consensus_pairs_mod_seq BEFORE INSERT OR UPDATE ON consensus_pairs
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();
CREATE TRIGGER consensus_pairs_append_only BEFORE UPDATE OR DELETE ON consensus_pairs
  FOR EACH ROW EXECUTE FUNCTION corpus_append_only();

-- Items needing a human admin decision. Mutable (open -> resolved) but never deleted.
CREATE TABLE IF NOT EXISTS disputes (
  dispute_id     uuid PRIMARY KEY,
  bucket         int  NOT NULL,
  asset_id       uuid NOT NULL REFERENCES assets(asset_id),
  task_id        uuid NOT NULL REFERENCES tasks(task_id),       -- the task whose fate is decided
  kind           text NOT NULL CHECK (kind IN ('consensus_disagreement','review_rejected',
                   'recheck_failed','gold_failed')),
  ref_id         uuid,                                           -- pair_id or review_id
  state          text NOT NULL CHECK (state IN ('open','resolved')) DEFAULT 'open',
  resolution     text CHECK (resolution IN ('approve','reject')),
  resolved_by    uuid,
  resolution_note text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  resolved_at    timestamptz,
  mod_seq        bigint NOT NULL DEFAULT 0,
  CHECK ((state = 'resolved') = (resolution IS NOT NULL AND resolved_by IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS disputes_one_open_per_task ON disputes (task_id) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS disputes_open_idx ON disputes (created_at) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS disputes_bucket_idx ON disputes (bucket, mod_seq);
CREATE TRIGGER disputes_mod_seq BEFORE INSERT OR UPDATE ON disputes
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();

-- Approved-work ledger (future payments). Append-only, at most ONE row per task ever.
-- If approved work is later reversed (recheck failed), a 'reversal' row is appended; the
-- original row is never edited.
CREATE TABLE IF NOT EXISTS work_ledger (
  entry_id     uuid PRIMARY KEY,
  bucket       int  NOT NULL,
  task_id      uuid NOT NULL REFERENCES tasks(task_id),
  worker_id    uuid NOT NULL,
  entry_type   text NOT NULL CHECK (entry_type IN ('approved','reversal')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  mod_seq      bigint NOT NULL DEFAULT 0,
  UNIQUE (task_id, entry_type)                                    -- never approved twice
);
CREATE INDEX IF NOT EXISTS work_ledger_worker_idx ON work_ledger (worker_id, created_at);
CREATE INDEX IF NOT EXISTS work_ledger_bucket_idx ON work_ledger (bucket, mod_seq);
CREATE TRIGGER work_ledger_mod_seq BEFORE INSERT OR UPDATE ON work_ledger
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();
CREATE TRIGGER work_ledger_append_only BEFORE UPDATE OR DELETE ON work_ledger
  FOR EACH ROW EXECUTE FUNCTION corpus_append_only();

-- Labels pulled from exports (cut-off rechecks, admin rejections). Append-only.
CREATE TABLE IF NOT EXISTS export_exclusions (
  label_id    uuid PRIMARY KEY REFERENCES label_versions(label_id),
  bucket      int NOT NULL,
  reason      text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  mod_seq     bigint NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS export_exclusions_bucket_idx ON export_exclusions (bucket, mod_seq);
CREATE TRIGGER export_exclusions_mod_seq BEFORE INSERT OR UPDATE ON export_exclusions
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();
CREATE TRIGGER export_exclusions_append_only BEFORE UPDATE OR DELETE ON export_exclusions
  FOR EACH ROW EXECUTE FUNCTION corpus_append_only();

-- Idempotency: one row per (worker, bucket, key) — keys are scoped to the bucket of the entity
-- they act on (decisions.md #16: a worker-global key cannot be enforced across shards, and a
-- bucket-less PK made a later bucket move collide). Same key + same request hash => replay stored
-- response. Same key + different hash => IDEMPOTENCY_CONFLICT. Written in the SAME
-- transaction as the effect. Bucketed so it migrates with the data it protects.
CREATE TABLE IF NOT EXISTS idempotency_keys (
  worker_id     uuid NOT NULL,
  key           text NOT NULL,
  bucket        int  NOT NULL,
  operation     text NOT NULL,          -- 'submit' | 'review' | 'admin_resolve' | ...
  request_hash  text NOT NULL,          -- sha256 of canonical JSON request
  response      jsonb NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  mod_seq       bigint NOT NULL DEFAULT 0,
  PRIMARY KEY (worker_id, bucket, key)
);
CREATE INDEX IF NOT EXISTS idempotency_keys_bucket_idx ON idempotency_keys (bucket, mod_seq);
CREATE TRIGGER idempotency_keys_mod_seq BEFORE INSERT OR UPDATE ON idempotency_keys
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();
CREATE TRIGGER idempotency_keys_append_only BEFORE UPDATE OR DELETE ON idempotency_keys
  FOR EACH ROW EXECUTE FUNCTION corpus_append_only();

-- Transactional outbox. Written in the SAME transaction as the state change.
-- The relay publishes rows with published_at IS NULL in seq order and then sets
-- published_at (the only permitted update). Consumers dedupe on event_id.
CREATE TABLE IF NOT EXISTS outbox (
  seq           bigserial PRIMARY KEY,
  event_id      uuid NOT NULL UNIQUE,
  bucket        int  NOT NULL,
  event_type    text NOT NULL,
  aggregate_id  uuid NOT NULL,
  payload       jsonb NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  published_at  timestamptz,
  mod_seq       bigint NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS outbox_unpublished_idx ON outbox (seq) WHERE published_at IS NULL;
CREATE INDEX IF NOT EXISTS outbox_bucket_idx ON outbox (bucket, mod_seq);
CREATE TRIGGER outbox_mod_seq BEFORE INSERT OR UPDATE ON outbox
  FOR EACH ROW EXECUTE FUNCTION corpus_set_mod_seq();

-- >>> PART 2: IDENTITY SCHEMA (global, single database) --------------------------------

-- (Uses pgcrypto too; extension statement repeated by the migrator.)

CREATE TABLE IF NOT EXISTS shards (
  shard_id     text PRIMARY KEY,                 -- e.g. "shard-0"
  dsn          text NOT NULL,                    -- postgres://... (secret-free locally)
  state        text NOT NULL CHECK (state IN ('provisioning','active','draining','retired')),
  created_at   timestamptz NOT NULL DEFAULT now()
);

-- The routing table. 4096 rows always. epoch increments on every move of that bucket.
CREATE TABLE IF NOT EXISTS bucket_shard_map (
  bucket     int PRIMARY KEY CHECK (bucket BETWEEN 0 AND 4095),
  shard_id   text NOT NULL REFERENCES shards(shard_id),
  epoch      bigint NOT NULL DEFAULT 1,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Global map version, bumped on every bucket move; routers poll it cheaply.
CREATE TABLE IF NOT EXISTS routing_version (
  id       int PRIMARY KEY CHECK (id = 1),
  version  bigint NOT NULL
);
INSERT INTO routing_version VALUES (1, 1) ON CONFLICT DO NOTHING;

-- Bucket migrations (rebalancer saga state; resumable after crash).
CREATE TABLE IF NOT EXISTS bucket_migrations (
  migration_id   uuid PRIMARY KEY,
  bucket         int NOT NULL,
  source_shard   text NOT NULL REFERENCES shards(shard_id),
  target_shard   text NOT NULL REFERENCES shards(shard_id),
  phase          text NOT NULL CHECK (phase IN ('planned','copying','catching_up','fenced',
                   'switched','cleaned','aborted')),
  watermark      bigint NOT NULL DEFAULT 0,      -- source mod_seq copied up to
  started_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  CHECK (source_shard <> target_shard)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_migration_per_bucket ON bucket_migrations (bucket)
  WHERE phase NOT IN ('cleaned','aborted');

CREATE TABLE IF NOT EXISTS projects (
  project_id          uuid PRIMARY KEY,
  name                text NOT NULL,
  schema_id           text NOT NULL,           -- task-type schema id, e.g. "bbox"
  schema_version      int  NOT NULL,
  double_label_rate   double precision NOT NULL DEFAULT 0.10 CHECK (double_label_rate BETWEEN 0 AND 1),
  spot_check_rate     double precision NOT NULL DEFAULT 0.10 CHECK (spot_check_rate BETWEEN 0 AND 1),
  trial_size          int NOT NULL DEFAULT 100,
  comparer            text NOT NULL,           -- e.g. "bbox_iou"
  comparer_params     jsonb NOT NULL DEFAULT '{}'::jsonb,  -- e.g. {"iou_min":0.9}
  lease_seconds       int NOT NULL DEFAULT 600,
  created_at          timestamptz NOT NULL DEFAULT now()
);

-- Ladder statuses:
--   trial       : may claim only gold tasks of the project; needs trial_size passes, 0 fails
--   trial_failed: failed a gold item; may not claim (admin may reset)
--   standard    : normal labeling with spot checks
--   probation   : failed a spot check; ALL past labels queued for recheck; every new label reviewed
--   flagged     : probation finished with no further bad labels; back to normal work, flag kept
--   reviewer    : promoted; may claim review/recheck tasks AND label tasks
--   cut_off     : may not claim or submit anything; all past work rechecked
CREATE TABLE IF NOT EXISTS workers (
  worker_id        uuid PRIMARY KEY,
  display_name     text NOT NULL,
  country          text NOT NULL CHECK (country IN ('US','MX','CO','OTHER')),
  status           text NOT NULL CHECK (status IN ('trial','trial_failed','standard','probation',
                     'flagged','reviewer','cut_off')) DEFAULT 'trial',
  status_version   bigint NOT NULL DEFAULT 1,     -- bumped on every status change (cache key)
  flagged          boolean NOT NULL DEFAULT false,
  trial_passes     int NOT NULL DEFAULT 0,
  checks_passed    int NOT NULL DEFAULT 0,        -- spot checks + consensus agreements
  checks_failed    int NOT NULL DEFAULT 0,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

-- Append-only log of every ladder-relevant fact. source_event_id makes event consumption
-- idempotent: the same bus event applied twice inserts once.
CREATE TABLE IF NOT EXISTS score_events (
  score_event_id  uuid PRIMARY KEY,
  worker_id       uuid NOT NULL REFERENCES workers(worker_id),
  source_event_id uuid NOT NULL,   -- dedupe key is (source_event_id, worker_id, kind): one bus
                                   -- event may yield several facts (e.g. ConsensusCompared → 2 workers)
  kind            text NOT NULL CHECK (kind IN ('gold_pass','gold_fail','check_pass','check_fail',
                    'recheck_pass','recheck_fail','status_change')),
  task_id         uuid,
  detail          jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source_event_id, worker_id, kind)
);
CREATE INDEX IF NOT EXISTS score_events_worker_idx ON score_events (worker_id, created_at);

-- Read model: which tasks a worker submitted, built from LabelSubmitted events.
-- NOT authoritative for rechecks (sagas fan out to every shard by worker_id); used by dashboards.
CREATE TABLE IF NOT EXISTS worker_task_index (
  worker_id   uuid NOT NULL,
  task_id     uuid NOT NULL,
  bucket      int  NOT NULL,
  label_id    uuid NOT NULL,
  created_at  timestamptz NOT NULL,
  PRIMARY KEY (worker_id, task_id)
);

-- Probation / cut-off recheck sagas. Resumable: `cursor` records per-shard progress.
CREATE TABLE IF NOT EXISTS sagas (
  saga_id      uuid PRIMARY KEY,
  kind         text NOT NULL CHECK (kind IN ('probation_recheck','cutoff_recheck')),
  worker_id    uuid NOT NULL REFERENCES workers(worker_id),
  state        text NOT NULL CHECK (state IN ('running','waiting_results','done','failed')),
  started_status_version bigint NOT NULL,
  not_before   timestamptz NOT NULL,           -- scan only after status-cache TTL has elapsed
  cursor       jsonb NOT NULL DEFAULT '{}'::jsonb,  -- {"shard-0": {"last_created_at":..., "done": true}, ...}
  queued       int NOT NULL DEFAULT 0,
  passed       int NOT NULL DEFAULT 0,
  failed       int NOT NULL DEFAULT 0,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_saga_per_worker_kind ON sagas (worker_id, kind)
  WHERE state IN ('running','waiting_results');

-- Consumer dedupe for identity-side consumers that don't write score_events.
CREATE TABLE IF NOT EXISTS consumed_events (
  consumer   text NOT NULL,
  event_id   uuid NOT NULL,
  consumed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (consumer, event_id)
);
