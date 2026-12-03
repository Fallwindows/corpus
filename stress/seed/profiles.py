"""Seed data model: per-asset profiles (state mix) and the SQL that realises them.

Every asset has `tasks_per_asset` (default 3) task rows, laid out by its profile. Profiles are
chosen deterministically from the asset hash (so a re-run produces identical rows):

  backlog  all slots label/queued               (claim backlog: label pool)
  plain    all slots label/approved
  dagree   L0 approved, D approved (pair agreed), L approved          (double-labeled, agreed)
  ddis     L0 disputed, D disputed, open consensus_disagreement disputes on both
  dres     like ddis but disputes resolved: L0 approved, D rejected (+ export_exclusion)
  cq       L0 in_consensus, D queued                                  (double_label claim backlog)
  rok      L0 approved, R approved (review approve), L approved
  rrej     L0 disputed, R approved (review reject), open review_rejected dispute
  rq       L0 in_review, R queued                                     (review claim backlog)
  gold     no tasks; assets.gold_answer set (trial items)

L = label, D = double_label child of slot 0, R = review child of slot 0; extra slots >= 3 are
plain labels (approved; queued in backlog). Nothing is `leased`/`submitted` (quiescent seed).
"""
from __future__ import annotations

from dataclasses import dataclass, field

SEED_VERSION = 1

# (profile, share of assets). `plain` takes the remainder. Chosen so that ~10% of label tasks are
# double-labeled (26.4% of assets carry a D child; ~2.64 label tasks/asset => D/label = 10.0%) and
# ~4% are reviewed (review children share the 3-slot budget).
# `backlog` MUST stay first (its share is used for the creation-time split).
DEFAULT_MIX: list[tuple[str, float]] = [
    ("backlog", 0.05), ("cq", 0.010), ("rq", 0.020), ("dagree", 0.2286), ("ddis", 0.020),
    ("dres", 0.005), ("rok", 0.075), ("rrej", 0.005),
]

Slot = tuple[str, str, "int | None", bool, bool]  # kind, state, parent_slot, has_label, ledger


def _L(state: str) -> Slot:
    return ("label", state, None, state != "queued", state == "approved")


def _D(state: str) -> Slot:
    return ("double_label", state, 0, state != "queued", state == "approved")


def _R(state: str) -> Slot:
    return ("review", state, 0, False, False)


def layout(profile: str, tasks_per_asset: int) -> list[Slot]:
    q, a = _L("queued"), _L("approved")
    base = {
        "backlog": [q, q, q],
        "plain": [a, a, a],
        "dagree": [a, _D("approved"), a],
        "ddis": [_L("disputed"), _D("disputed"), a],
        "dres": [a, _D("rejected"), a],
        "cq": [_L("in_consensus"), _D("queued"), a],
        "rok": [a, _R("approved"), a],
        "rrej": [_L("disputed"), _R("approved"), a],
        "rq": [_L("in_review"), _R("queued"), a],
        "gold": [],
    }[profile]
    if profile == "gold":
        return []
    extra = q if profile == "backlog" else a
    return base + [extra] * max(0, tasks_per_asset - 3)


@dataclass(frozen=True)
class SeedParams:
    assets: int
    tasks_per_asset: int = 3
    projects: int = 3
    workers: int = 5000
    reviewer_share: float = 0.10
    gold_per_project: int = 300
    seed: str = "cpx-seed-v1"
    mix: tuple = field(default_factory=lambda: tuple(DEFAULT_MIX))

    def __post_init__(self):
        if self.tasks_per_asset < 3:
            raise ValueError("tasks_per_asset must be >= 3 (profiles need 3 slots)")
        if self.workers < 20:
            raise ValueError("need at least 20 workers")

    def fingerprint(self) -> str:
        return (f"v{SEED_VERSION};assets={self.assets};tpa={self.tasks_per_asset};proj={self.projects};"
                f"workers={self.workers};rev={self.reviewer_share};gold={self.gold_per_project};"
                f"seed={self.seed};mix={self.mix}")

    @property
    def n_label_workers(self) -> int:
        return self.workers - max(1, int(self.workers * self.reviewer_share))

    @property
    def gold_total(self) -> int:
        return min(4096, self.gold_per_project * self.projects)


def project_uuid_sql(k: str) -> str:
    return f"md5('cpx-project-'||{k})::uuid"


def worker_uuid_sql(i: str) -> str:
    return f"md5('cpx-worker-'||{i})::uuid"


ADMIN_UUID_SQL = "md5('cpx-admin')::uuid"


def _payload(m: str, shift: str = "0") -> str:
    """bbox payload from a 16-byte md5 bytea expression `m`."""
    return (f"jsonb_build_object('boxes', jsonb_build_array(jsonb_build_object("
            f"'x', get_byte({m},0)*8 + {shift}, 'y', get_byte({m},1)*4, 'w', 20+get_byte({m},2), "
            f"'h', 20+get_byte({m},3), 'cls', (ARRAY['person','car','truck','bike'])[1+get_byte({m},4)%4])))")


def profile_case(mix, u: str = "u") -> str:
    acc, parts = 0.0, []
    for name, share in mix:
        acc += share
        parts.append(f"WHEN {u} < {acc!r} THEN '{name}'")
    return "CASE " + " ".join(parts) + " ELSE 'plain' END"


def profile_values(tasks_per_asset: int, mix) -> str:
    rows = []
    for name in [m[0] for m in mix] + ["plain"]:
        for slot, (kind, state, parent, has_label, ledger) in enumerate(layout(name, tasks_per_asset)):
            rows.append("('%s',%d,'%s','%s',%s,%s,%s)" % (
                name, slot, kind, state, "NULL::int" if parent is None else parent,
                str(has_label).lower(), str(ledger).lower()))
    return ",\n".join(rows)


def batch_sql(p: SeedParams) -> list[str]:
    """Statements run in ONE transaction per bucket batch. The first statement takes the parameters
    ($1 int[] buckets, $2 bigint total assets, $3 uuid[] worker ids, $4 uuid[] project ids) and
    stores them in temp table s_cfg; the rest take none."""
    NL = p.n_label_workers
    gold_total = p.gold_total
    pm_a = "decode(md5(sha||':p0'),'hex')"
    is_gold = f"(j = 0 AND bucket < {gold_total})"
    cfg = ("CREATE TEMP TABLE s_cfg ON COMMIT DROP AS SELECT $1::int[] AS b, $2::bigint AS n, "
           "$3::uuid[] AS w, $4::uuid[] AS pr;")
    plan = f"""
CREATE TEMP TABLE s_a ON COMMIT DROP AS
WITH b AS (
  SELECT x AS bucket, ((SELECT n FROM s_cfg)/4096 + (CASE WHEN x < (SELECT n FROM s_cfg) % 4096 THEN 1 ELSE 0 END)) AS n
  FROM unnest((SELECT b FROM s_cfg)) x),
g AS (
  SELECT b.bucket, j::int AS j,
         lpad(to_hex(b.bucket),3,'0') ||
           substr(encode(sha256(convert_to('{p.seed}:'||b.bucket||':'||j,'UTF8')),'hex'),1,61) AS sha
  FROM b, LATERAL generate_series(0, b.n-1) j),
h AS (
  SELECT g.*, sha256(convert_to(g.sha,'UTF8')) AS hb FROM g),
h2 AS (
  SELECT h.*, (get_byte(hb,0)*65536+get_byte(hb,1)*256+get_byte(hb,2))/16777216.0 AS u,
         (get_byte(hb,9)*256+get_byte(hb,10))/65536.0 AS u2 FROM h)
SELECT bucket, j, sha, hb, u2,
  md5('a:'||sha)::uuid AS asset_id,
  CASE WHEN {is_gold} THEN 'gold' ELSE {profile_case(p.mix)} END AS profile,
  (((SELECT pr FROM s_cfg))[1 + (CASE WHEN {is_gold} THEN bucket ELSE get_byte(hb,3) END) % {p.projects}]) AS project_id,
  ((get_byte(hb,4)*65536+get_byte(hb,5)*256+get_byte(hb,6)) % {NL}) AS w0,
  ({NL} + ((get_byte(hb,7)*256+get_byte(hb,8)) % ({p.workers} - {NL}))) AS r0,
  CASE WHEN u < {p.mix[0][1]!r} AND NOT {is_gold}
       THEN now() - (u2*3*86400) * interval '1 second'
       ELSE now() - ((0.05+0.95*u2)*120*86400) * interval '1 second' END AS t
FROM h2;
"""
    tasks = f"""
CREATE TEMP TABLE s_t ON COMMIT DROP AS
WITH prof(profile, slot, kind, state, parent, has_label, ledger) AS (VALUES
{profile_values(p.tasks_per_asset, p.mix)})
SELECT a.bucket, a.sha, a.asset_id, a.project_id, a.profile, a.hb, a.t,
  pr.slot, pr.kind, pr.state, pr.parent, pr.has_label, pr.ledger,
  md5(a.sha||':t'||pr.slot)::uuid AS task_id,
  CASE WHEN pr.parent IS NULL THEN NULL ELSE md5(a.sha||':t'||pr.parent)::uuid END AS parent_task_id,
  CASE WHEN pr.kind = 'review' THEN ((SELECT w FROM s_cfg))[1 + a.r0] ELSE ((SELECT w FROM s_cfg))[1 + (a.w0 + pr.slot) % {NL}] END AS wid,
  CASE WHEN pr.parent IS NULL THEN NULL ELSE ((SELECT w FROM s_cfg))[1 + (a.w0 + pr.parent) % {NL}] END AS parent_wid,
  CASE WHEN pr.state = 'queued' AND a.profile = 'backlog' THEN a.t ELSE a.t + pr.slot * interval '10 minutes' END AS created_at,
  decode(md5(a.sha||':p'||(CASE WHEN a.profile = 'dagree' AND pr.slot = 1 THEN 0 ELSE pr.slot END)),'hex') AS pm,
  (a.profile IN ('ddis','dres') AND pr.slot = 1) AS shifted
FROM s_a a JOIN prof pr ON pr.profile = a.profile;
"""
    ins = [
        f"""INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes, width, height,
  duration_ms, renditions, gold_answer, created_at)
SELECT asset_id, sha, bucket, project_id,
  'raw/'||substr(project_id::text,1,8)||'/'||substr(sha,1,2)||'/'||sha||'.mp4', 'video',
  20000000 + ((get_byte(hb,11)*65536+get_byte(hb,12)*256+get_byte(hb,13))*3.6)::bigint,
  (ARRAY[1280,1920,3840])[1+get_byte(hb,14)%3], (ARRAY[720,1080,2160])[1+get_byte(hb,14)%3],
  20000 + (get_byte(hb,15)*256+get_byte(hb,16))::int,
  jsonb_build_object('thumb', 'thumb/'||substr(sha,1,2)||'/'||sha||'.jpg'),
  CASE WHEN profile = 'gold' THEN {_payload(pm_a)} END,
  t - interval '1 day'
FROM s_a;""",
        # self-FK parent_task_id is checked at end of statement
        """INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id, lease_version,
  excluded_workers, priority, created_at, updated_at)
SELECT task_id, bucket, asset_id, project_id, kind, state, parent_task_id,
  CASE WHEN state = 'queued' THEN 0 ELSE 1 END,
  CASE WHEN kind IN ('double_label','review') THEN ARRAY[parent_wid] ELSE '{}'::uuid[] END,
  CASE kind WHEN 'double_label' THEN 10 WHEN 'review' THEN 5
            ELSE CASE WHEN profile = 'backlog' THEN get_byte(hb,17) % 3 ELSE 0 END END,
  created_at,
  CASE WHEN state = 'queued' THEN created_at ELSE created_at + interval '5 minutes' END
FROM s_t;""",
        """INSERT INTO leases (task_id, lease_version, bucket, worker_id, granted_at, expires_at)
SELECT task_id, 1, bucket, wid, created_at, created_at + interval '10 minutes' FROM s_t WHERE state <> 'queued';""",
        f"""INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, lease_version,
  schema_id, schema_version, payload, idempotency_key, created_at)
SELECT md5(sha||':l'||slot)::uuid, task_id, bucket, asset_id, project_id, wid, 1, 'bbox', 1,
  {_payload('pm', "CASE WHEN shifted THEN 640 ELSE 0 END")},
  'seed-'||substr(task_id::text,1,13), created_at + interval '5 minutes'
FROM s_t WHERE has_label;""",
        """INSERT INTO reviews (review_id, review_task_id, reviewed_task_id, label_id, bucket, reviewer_id, labeler_id,
  decision, reason, is_recheck, idempotency_key, created_at)
SELECT md5(sha||':r')::uuid, task_id, parent_task_id, md5(sha||':l0')::uuid, bucket, wid, parent_wid,
  CASE WHEN profile = 'rok' THEN 'approve' ELSE 'reject' END,
  CASE WHEN profile = 'rrej' THEN 'low quality' END, false,
  'seed-r-'||substr(task_id::text,1,13), created_at + interval '5 minutes'
FROM s_t WHERE kind = 'review' AND state = 'approved';""",
        """INSERT INTO consensus_pairs (pair_id, bucket, asset_id, first_task_id, second_task_id, first_label_id,
  second_label_id, first_worker_id, second_worker_id, score, agreed, comparer, created_at)
SELECT md5(sha||':pair')::uuid, bucket, asset_id, parent_task_id, task_id, md5(sha||':l0')::uuid,
  md5(sha||':l1')::uuid, parent_wid, wid, CASE WHEN profile = 'dagree' THEN 1.0 ELSE 0.35 END,
  profile = 'dagree', 'bbox_iou@1', created_at + interval '5 minutes'
FROM s_t WHERE kind = 'double_label' AND has_label;""",
        """INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, ref_id, state, resolution, resolved_by,
  resolution_note, created_at, resolved_at, card_ref, choice, mode, decision_ms)
SELECT md5(sha||':d'||slot)::uuid, bucket, asset_id, task_id,
  CASE WHEN profile = 'rrej' THEN 'review_rejected' ELSE 'consensus_disagreement' END,
  CASE WHEN profile = 'rrej' THEN md5(sha||':r')::uuid ELSE md5(sha||':pair')::uuid END,
  CASE WHEN profile = 'dres' THEN 'resolved' ELSE 'open' END,
  CASE WHEN profile = 'dres' THEN (CASE slot WHEN 0 THEN 'approve' ELSE 'reject' END) END,
  CASE WHEN profile = 'dres' THEN """ + ADMIN_UUID_SQL + """ END,
  CASE WHEN profile = 'dres' THEN 'seeded resolution' END,
  created_at + interval '10 minutes',
  CASE WHEN profile = 'dres' THEN created_at + interval '1 day' END,
  -- a resolved pair is one decision card (Rapid Resolve, decisions.md #57): same card_ref and choice
  CASE WHEN profile = 'dres' THEN 'c' || lpad(to_hex(bucket), 3, '0') || replace(md5(sha||':pair')::text, '-', '') END,
  CASE WHEN profile = 'dres' THEN 'a_right' END,
  CASE WHEN profile = 'dres' THEN 'rapid' END,
  CASE WHEN profile = 'dres' THEN 2300 END
FROM s_t WHERE (profile IN ('ddis','dres') AND slot IN (0,1)) OR (profile = 'rrej' AND slot = 0);""",
        """INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type, created_at)
SELECT md5(sha||':w'||slot)::uuid, bucket, task_id, wid, 'approved', created_at + interval '10 minutes'
FROM s_t WHERE ledger;""",
        """INSERT INTO export_exclusions (label_id, bucket, reason, created_at)
SELECT md5(sha||':l1')::uuid, bucket, 'admin_rejected', created_at + interval '1 day'
FROM s_t WHERE profile = 'dres' AND slot = 1;""",
    ]
    progress = (
        "INSERT INTO cpx_seed_progress (bucket, assets, tasks) SELECT x, "
        "(SELECT count(*) FROM s_a WHERE bucket = x), (SELECT count(*) FROM s_t WHERE bucket = x) "
        "FROM unnest((SELECT b FROM s_cfg)) x;")
    return [cfg, plan, tasks] + ins + [progress]
