"""Decision-card HTTP routes against the in-memory fakes: the contract the admin UI mirrors
(openapi.yaml, behavior.md 6a). The Postgres behaviour is tested in corpus/core/review/tests."""
import uuid

import httpx
import pytest

from corpus.api.app import create_app
from corpus.api.fakes import make_fake_services
from corpus.common.config import Settings

pytestmark = pytest.mark.asyncio(loop_scope="session")
ADMIN, ADMIN2 = str(uuid.uuid4()), str(uuid.uuid4())


def h(admin=ADMIN, key="k1"):
    out = {"X-Worker-Id": admin, "X-Admin": "1"}
    if key:
        out["Idempotency-Key"] = key
    return out


@pytest.fixture
def env():
    svc = make_fake_services()
    app = create_app(Settings(), services=svc)
    return svc.decisions, httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                            base_url="http://t")


def err(r, status, code):
    assert r.status_code == status, r.text
    assert r.json()["error"]["code"] == code


async def test_routes_are_admin_only(env):
    d, c = env
    card = d.add_card("review_reject")
    err(await c.get("/v1/admin/decisions", headers={"X-Worker-Id": ADMIN}), 403, "WORKER_NOT_ALLOWED")
    err(await c.post(f"/v1/admin/decisions/{card.card_ref}/hold", headers={"X-Worker-Id": ADMIN}), 403,
        "WORKER_NOT_ALLOWED")
    err(await c.post(f"/v1/admin/decisions/{card.card_ref}/resolve", json={"choice": "uphold"},
                     headers={"X-Worker-Id": ADMIN, "Idempotency-Key": "k"}), 403, "WORKER_NOT_ALLOWED")
    err(await c.get("/v1/admin/stats/resolve"), 403, "WORKER_NOT_ALLOWED")


async def test_list_filters_order_exclude_and_queue_size(env):
    d, c = env
    a = d.add_card("review_reject")
    b = d.add_card("gold_fail")
    m = d.add_card("major_fix", class_pair="calf:cow")
    body = (await c.get("/v1/admin/decisions", headers=h())).json()
    assert [x["card_ref"] for x in body["cards"]] == [a.card_ref, b.card_ref, m.card_ref]
    assert body["queue_size"] == 3
    one = (await c.get("/v1/admin/decisions?kind=gold_fail", headers=h())).json()
    assert [x["card_ref"] for x in one["cards"]] == [b.card_ref] and one["queue_size"] == 1
    cp = (await c.get("/v1/admin/decisions?class_pair=calf:cow", headers=h())).json()
    assert [x["card_ref"] for x in cp["cards"]] == [m.card_ref]
    ex = (await c.get(f"/v1/admin/decisions?exclude={a.card_ref},{b.card_ref}", headers=h())).json()
    assert [x["card_ref"] for x in ex["cards"]] == [m.card_ref]
    assert len((await c.get("/v1/admin/decisions?limit=2", headers=h())).json()["cards"]) == 2
    err(await c.get("/v1/admin/decisions?order=nope", headers=h()), 422, "INVALID_PAYLOAD")
    err(await c.get("/v1/admin/decisions?class_pair=cow:calf", headers=h()), 422, "INVALID_PAYLOAD")
    err(await c.get("/v1/admin/decisions?kind=bogus", headers=h()), 422, "INVALID_PAYLOAD")
    err(await c.get("/v1/admin/decisions?limit=51", headers=h()), 422, "INVALID_PAYLOAD")


async def test_own_work_is_hidden_and_refused(env):
    d, c = env
    mine = d.add_card("review_reject", labeler=uuid.UUID(ADMIN))
    other = d.add_card("review_reject")
    cards = (await c.get("/v1/admin/decisions", headers=h())).json()["cards"]
    assert [x["card_ref"] for x in cards] == [other.card_ref]
    err(await c.post(f"/v1/admin/decisions/{mine.card_ref}/resolve", json={"choice": "uphold"}, headers=h()),
        403, "WORKER_NOT_ALLOWED")
    rev = d.add_card("review_reject", reviewer=uuid.UUID(ADMIN))
    err(await c.post(f"/v1/admin/decisions/{rev.card_ref}/resolve", json={"choice": "uphold"}, headers=h("%s" % ADMIN, "k2")),
        403, "WORKER_NOT_ALLOWED")


async def test_resolve_choice_table_idempotency_and_409(env):
    d, c = env
    card = d.add_card("disagreement")
    url = f"/v1/admin/decisions/{card.card_ref}/resolve"
    err(await c.post(url, json={"choice": "uphold"}, headers=h()), 422, "INVALID_PAYLOAD")      # wrong type
    err(await c.post(url, json={"choice": "both_wrong"}, headers=h()), 422, "INVALID_PAYLOAD")  # note needed
    body = {"choice": "a_right", "decision_ms": 1200, "mode": "rapid", "reasons": ["x"]}
    r = await c.post(url, json=body, headers=h())
    assert r.status_code == 200, r.text
    res = r.json()
    assert [x["task_state"] for x in res["results"]] == ["approved", "rejected"]    # A approved, B rejected
    rep = await c.post(url, json=body, headers=h())
    assert rep.status_code == 200 and rep.headers["Idempotent-Replay"] == "true" and rep.json() == res
    err(await c.post(url, json={**body, "choice": "b_right"}, headers=h()), 409, "IDEMPOTENCY_CONFLICT")
    err(await c.post(url, json=body, headers=h(ADMIN2, "other")), 409, "INVALID_STATE")      # already resolved
    err(await c.post(f"/v1/admin/decisions/garbage/resolve", json=body, headers=h()), 404, "NOT_FOUND")
    err(await c.post(url, json=body, headers={"X-Worker-Id": ADMIN, "X-Admin": "1"}), 400, "BAD_REQUEST")


@pytest.mark.parametrize("kind,choice,states", [
    ("disagreement", "b_right", ["rejected", "approved"]), ("disagreement", "both_fine", ["approved"] * 2),
    ("review_reject", "uphold", ["rejected"]), ("review_reject", "overturn", ["approved"]),
    ("major_fix", "use_correction", ["approved"]), ("major_fix", "keep_original", ["approved"]),
    ("recheck_fail", "uphold", ["rejected"]), ("gold_fail", "pass_them", ["approved"]),
    ("gold_fail", "fail_stands", ["rejected"])])
async def test_every_choice_resolves_every_dispute(env, kind, choice, states):
    d, c = env
    card = d.add_card(kind)
    r = await c.post(f"/v1/admin/decisions/{card.card_ref}/resolve", json={"choice": choice}, headers=h())
    assert r.status_code == 200, r.text
    assert [x["task_state"] for x in r.json()["results"]] == states
    assert len(r.json()["results"]) == len(card.dispute_refs)


async def test_hold_and_hidden_from_others(env):
    d, c = env
    card = d.add_card("review_reject")
    r = await c.post(f"/v1/admin/decisions/{card.card_ref}/hold", headers={"X-Worker-Id": ADMIN, "X-Admin": "1"})
    assert r.json()["held"] is True and r.json()["held_by"] == ADMIN
    assert (await c.post(f"/v1/admin/decisions/{card.card_ref}/hold",
                         headers={"X-Worker-Id": ADMIN2, "X-Admin": "1"})).json() == {
        "card_ref": card.card_ref, "held": False, "held_by": ADMIN, "ttl_s": 60,
        "best_effort": True, "skipped": False}
    assert (await c.get("/v1/admin/decisions", headers=h(ADMIN2))).json()["cards"] == []
    assert len((await c.get("/v1/admin/decisions", headers=h(ADMIN))).json()["cards"]) == 1
    d.redis_down = True
    assert (await c.post(f"/v1/admin/decisions/{card.card_ref}/hold",
                         headers={"X-Worker-Id": ADMIN2, "X-Admin": "1"})).json()["skipped"] is True


async def test_bulk(env):
    d, c = env
    lab = uuid.uuid4()
    for _ in range(3):
        d.add_card("review_reject", labeler=lab)
    d.add_card("review_reject")
    body = {"filter": {"kind": "review_reject", "labeler_id": str(lab)}, "choice": "uphold",
            "note": "all bad", "expected_count": 3}
    err(await c.post("/v1/admin/decisions/bulk", json={**body, "expected_count": 2}, headers=h(key="b1")),
        409, "INVALID_STATE")
    err(await c.post("/v1/admin/decisions/bulk", json={**body, "expected_count": 201}, headers=h(key="b1")),
        422, "INVALID_PAYLOAD")
    err(await c.post("/v1/admin/decisions/bulk", json={**body, "choice": "use_correction"}, headers=h(key="b1")),
        422, "INVALID_PAYLOAD")
    err(await c.post("/v1/admin/decisions/bulk", json={**body, "note": ""}, headers=h(key="b1")),
        422, "INVALID_PAYLOAD")
    r = await c.post("/v1/admin/decisions/bulk", json=body, headers=h(key="b1"))
    assert r.status_code == 200 and (r.json()["resolved"], r.json()["count"]) == (3, 3)
    again = await c.post("/v1/admin/decisions/bulk", json=body, headers=h(key="b1"))   # a retry
    assert again.status_code == 200 and (again.json()["replayed"], again.json()["resolved"]) == (3, 0)
    assert (await c.get("/v1/admin/decisions", headers=h())).json()["queue_size"] == 1


async def test_audit_cards_are_blind_and_a_collision_is_409(env):
    d, c = env
    from corpus.core.review.decisions import is_audit_sampled
    card = None
    while card is None or not is_audit_sampled(card.card_ref):
        card = d.add_card("review_reject")
    assert (await c.post(f"/v1/admin/decisions/{card.card_ref}/resolve", json={"choice": "uphold", "mode": "rapid"},
                         headers=h())).status_code == 200
    # a collision (audit false) is ALWAYS 409, even on an audit-sampled card
    err(await c.post(f"/v1/admin/decisions/{card.card_ref}/resolve", json={"choice": "uphold"},
                     headers=h(ADMIN2, "x")), 409, "INVALID_STATE")
    mine = (await c.get("/v1/admin/decisions?limit=50", headers=h(ADMIN))).json()["cards"]
    assert not any(x["audit"] for x in mine)                                   # not for the first admin
    cards = [x for x in (await c.get("/v1/admin/decisions", headers=h(ADMIN2))).json()["cards"] if x["audit"]]
    assert len(cards) == 1 and cards[0]["card_ref"] == card.card_ref and cards[0]["resolution"] is None
    assert cards[0]["suggestion"] is None and cards[0]["state"] == "resolved"
    r = await c.post(f"/v1/admin/decisions/{card.card_ref}/resolve", json={"choice": "overturn", "audit": True},
                     headers=h(ADMIN2, "a1"))
    assert r.json()["audit_recorded"] is True and r.json()["results"] == []
    err(await c.post(f"/v1/admin/decisions/{card.card_ref}/resolve", json={"choice": "uphold", "audit": True},
                     headers=h(str(uuid.uuid4()), "a2")), 409, "INVALID_STATE")      # settled
    st = (await c.get("/v1/admin/stats/resolve", headers=h())).json()
    assert st["audits_settled"] == 1 and st["admin_agreement_rate"] == 0.0 and len(st["recent_audit_disagreements"]) == 1


async def test_detail_resolved_list_and_stats(env):
    d, c = env
    cards = [d.add_card("review_reject") for _ in range(3)]
    for i, card in enumerate(cards):
        await c.post(f"/v1/admin/decisions/{card.card_ref}/resolve",
                     json={"choice": "uphold", "decision_ms": 1000 * (i + 1), "suggestion_shown": "uphold",
                           "suggestion_accepted": i != 0}, headers=h(key=f"r{i}"))
    ref = cards[0].dispute_refs[0]
    det = (await c.get(f"/v1/admin/disputes/{ref}", headers=h())).json()
    assert det["dispute"]["state"] == "resolved" and det["card"]["resolution"]["choice"] == "uphold"
    err(await c.get(f"/v1/admin/disputes/{'d' + '0' * 35}", headers=h()), 404, "NOT_FOUND")
    p1 = (await c.get("/v1/admin/disputes?state=resolved&limit=2", headers=h())).json()
    assert len(p1["items"]) == 2 and p1["next_cursor"]
    p2 = (await c.get(f"/v1/admin/disputes?state=resolved&limit=2&cursor={p1['next_cursor']}", headers=h())).json()
    assert len(p2["items"]) == 1 and p2["next_cursor"] is None
    assert (await c.get("/v1/admin/disputes", headers=h())).json() == []         # open list: a plain array
    err(await c.get("/v1/admin/disputes?state=bogus", headers=h()), 422, "INVALID_PAYLOAD")
    err(await c.get("/v1/admin/disputes?cursor=x", headers=h()), 422, "INVALID_PAYLOAD")
    st = (await c.get("/v1/admin/stats/resolve", headers=h())).json()
    assert st["resolved_cards"] == 3 and st["median_decision_ms"] == 2000
    assert (st["suggestions_shown"], st["suggestions_accepted"]) == (3, 2)
    assert st["queue"]["total"] == 0
