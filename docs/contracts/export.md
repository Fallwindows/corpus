# Export (export_version 1)

One export job writes one JSONL file with the approved work of ONE project. Decisions: `docs/decisions.md` #83.

## Routes (admin only; `openapi.yaml`)

| Route | Does |
| --- | --- |
| `POST /v1/admin/exports` `{project_id}` + `Idempotency-Key` | Starts a job. The same key returns the same job (`Idempotent-Replay: true`). 404 for an unknown project, 409 `INVALID_STATE` while another job of the project is `queued` or `running`. |
| `GET /v1/admin/exports/{job_id}` | The job: `status` (`queued`, `running`, `done`, `failed`), progress (`buckets_done` of `buckets_total`, `rows`, `bytes`), `error`, and on a `done` job a presigned `download_url` (15 minutes, made on every read). |
| `GET /v1/admin/exports?project_id=&limit=` | The newest jobs first (default 20, at most 50). |

A job that has not beaten its heartbeat for 60 seconds is shown as `failed` with the error
`interrupted: the export process stopped`; start a new one.

## The file

`exports/{project_id}/{job_id}.jsonl` in the media bucket. UTF-8, one JSON object per line, `\n` after
every line, no header, no trailer. Lines are ordered by bucket, then by `task_id` (both ascending), so
two exports of unchanged data are byte-identical.

```json
{"export_version":1,"project_id":"...","task_id":"...","asset":{"asset_id":"...","sha256":"...","width":1920,"height":1080},"schema_id":"bbox","schema_version":1,"source":"original","label":{"boxes":[{"x":0.1,"y":0.2,"w":0.3,"h":0.4,"cls":"cow"}]}}
```

| Field | Meaning |
| --- | --- |
| `export_version` | Always present, always `1`. A change that is not additive gets a new number. |
| `project_id`, `task_id` | The project and the approved work task (`label` or `double_label`). |
| `asset` | `asset_id`, `sha256` of the file, `width` and `height` in pixels (null when unknown). |
| `schema_id`, `schema_version` | The task type of `label` (the label's own schema, not the project's current one). |
| `source` | `original` (the labeler's label) or `correction` (a reviewer's correction that was applied). |
| `label` | The payload, in the schema of `schema_id`. |

## Which tasks, which label

One line per **approved** task, by `corpus/core/review/export_rule.py` (`pick_export`, decisions.md #56):

* only tasks in state `approved`, of kind `label` or `double_label` (gold, review and recheck tasks are not work);
* the **latest applied correction** when the task has one (a minor fix; or a major fix an admin resolved with
  `accept_correction`), else the original label unless it is excluded (`export_exclusions`: a label that failed
  a recheck);
* a correction an admin overruled ("keep the original") is not applied.

A double-labelled asset therefore gives two lines (one per approved task), both with the same `asset`.

## No worker ids

No line contains a labeler, reviewer or admin id, in any field, and no id of any kind other than
`project_id`, `task_id`, and `asset_id`. The invariant checker (I13) enforces it on the file.

## How it is read

The job takes the project's buckets (all 4096, in order) and reads each one through
`router.with_bucket` and `bucket_read` (a read-only REPEATABLE READ snapshot with the ownership check),
in pages of 1000 tasks with keyset paging on `task_id` (`task_id > last`, never OFFSET). A page is a
snapshot of one bucket on the shard that owns it right then. When a bucket moves between two pages the next
page is read from the new shard; `task_id` is unchanged by a move, so no row is missed and none is repeated.
A task that changes state between pages is exported in the state of the page that read it. The file is
streamed to S3 as a multipart upload from memory (parts of 8 MiB); nothing is written to the API's disk.
Rows are exported as of the page that read them: an export is not a point-in-time snapshot of the whole project.

## Event

`ExportFinished` (`events.json`, identity event) when a job ends: `job_id`, `project_id`, `status`,
`export_version`, `rows`, `bytes`, `error`. Best effort: the job row is the truth.
