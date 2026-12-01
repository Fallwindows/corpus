# FINDING-205: review/admin accept inputs the task engine rejects; oversize lease_token or NUL in reason/note gives 500

**Severity:** low. A malformed client input produces an INTERNAL 500 instead of 422 (or 409). No data effect, because the tx rolls back.

**Contract violated:** behavior.md §11 / openapi error model (422 INVALID_PAYLOAD for invalid requests; 500 is never a contract response). The engine already handles the same inputs. `PgTaskEngine._request_hash` maps orjson's 64-bit overflow to `InvalidPayload` (`corpus/core/tasks/engine.py` 123-129), and the submit and release paths range-check `lease_token` (303-304, 534-535). `schemas.check_storable` rejects NUL in payloads.

**Where:**
- `corpus/core/review/service.py:111` (`decide`) and `:245` (`resolve`) call `idem.request_hash(...)` without guarding it. `lease_token` ≥ 2**64 raises `TypeError: Integer exceeds 64-bit range`. Between 2**63 and 2**64 the value would instead fail at the bigint comparison.
- `ReviewRequest.reason` and `ResolveRequest.note` (`corpus/contracts/interfaces.py`) can contain `\u0000`. The INSERT into `reviews.reason` / UPDATE of `disputes.resolution_note` raises `asyncpg.CharacterNotInRepertoireError`. `_translate_db_error` and `map_db_error` do not map it.

**Reproduction (CONFIRMED by running)** against a real `PgReviewService` / `PgAdminService` on a temp cluster, through `create_app`, with the seeding helpers from `corpus/core/review/tests/helpers.py`:
```python
x = await cl.post(f"/v1/reviews/{s1.review_ref}/decide", headers=h("a"),
                  json={"lease_token": 2**70, "decision": "approve"})
x = await cl.post(f"/v1/reviews/{s2.review_ref}/decide", headers=h("b"),
                  json={"lease_token": s2.lease_version, "decision": "reject", "reason": "bad\u0000"})
x = await cl.post(f"/v1/admin/disputes/{d.dispute_ref}/resolve", headers={**h("c"), "X-Admin": "1"},
                  json={"resolution": "reject", "note": "n\u0000"})
```
Output:
```
decide lease_token=2**70: 500 {"error":{"code":"INTERNAL","message":"internal error"}}
decide reason with NUL : 500 {"error":{"code":"INTERNAL","message":"internal error"}}
resolve note with NUL  : 500 {"error":{"code":"INTERNAL","message":"internal error"}}
```
The server logs show `TypeError: Integer exceeds 64-bit range` and `CharacterNotInRepertoireError ... 0x00`.

**Suggested fix direction:** reuse the engine's guards. Wrap `request_hash` and map encoding errors to `InvalidPayload`. Range-check `lease_token` (out of range → LEASE_MISMATCH, as in submit). Reject NUL in `reason`/`note`, either with a pydantic validator on the request models (contract change) or in the services.


## Fixed in d9d7483
See merge commit message and decisions.md.
