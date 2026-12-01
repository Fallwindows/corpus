# FINDING-100: non-canonical task/dispute refs and sha256 prefixes are accepted; negative bucket leaks as a retryable 503

**Severity:** low-medium (wrong status class for malformed input; clients are told to retry forever).

**Contract:** behavior.md section 0 ("Decoding gives bucket + task_id"; `task_ref = f"t{bucket:03x}{task_id.hex}"`), openapi.yaml
`TaskRef` pattern `^t[0-9a-f]{35}$`, openapi submit 404 NOT_FOUND, test brief "bad refs rejected".

**Where:** `corpus/common/ids.py` `_parse` (and `bucket_of`) use `int(field, 16)`, which accepts a sign, `0x`, spaces,
underscores and upper case.

**Reproduction**
```python
from corpus.common.ids import parse_task_ref, bucket_of
parse_task_ref("t-01" + "a"*32)      # -> (-1, UUID(...))   expected ValueError
parse_task_ref("t0x1" + "a"*32)      # -> (1, ...)
parse_task_ref("t00A" + "ABCDEF"*5 + "AB")  # upper case accepted; pattern is lowercase only
bucket_of("-01" + "0"*61)            # -> -1  (expected ValueError)
```
HTTP: `POST /v1/tasks/t-01<32 hex>/submit` (valid headers/body) returns
`503 {"error":{"code":"UNAVAILABLE","message":"bucket -1 has no shard"}}` with `Retry-After`.

**Observed:** parsed as bucket -1; API answers 503 UNAVAILABLE (client is told to retry the same key).
**Expected:** `ValueError` in ids, `404 NOT_FOUND` at the API (same as other malformed refs, which do return 404).

**Tests:** `tests/unit/test_ui_ids.py::test_parse_rejects_noncanonical_bucket_field`,
`::test_parse_rejects_uppercase_ref`, `::test_bucket_of_never_returns_noncanonical`,
`tests/integration/test_it_routes.py::test_submit_noncanonical_ref_is_404_not_500` (all strict xfail).

**Suggested fix:** validate with a regex `^[0-9a-f]{3}[0-9a-f]{32}$` (and `^[0-9a-f]{64}$` in `bucket_of`) before `int()`.
