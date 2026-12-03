"""UI stage steps 2-3 (decisions.md #42-#50): classify@2, tags_jaccard, validate_for_project, project
config defaults, the lease's project brief, label_under_review as an object, presign TTL."""
from __future__ import annotations

import itertools
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import ValidationError

from corpus.api.app import PRESIGN_EXPIRY_S, create_app, lease_presign_ttl, presign_lease
from corpus.api.fakes import make_fake_services
from corpus.common.config import Settings
from corpus.common.errors import InvalidPayload
from corpus.contracts.interfaces import (AssetView, ClassExamples, Comparer, Lease, ProjectBrief,
                                         ProjectClass, ProjectConfig, TaskKind)
from corpus.core.consensus.comparers import get_comparer
from corpus.core.tasks.engine import project_brief
from corpus.core.tasks.schemas import (check_project_config, fix_allowed, validate_for_project,
                                       validate_payload)

TAGS = get_comparer("tags_jaccard")


def cls(i: str, color: str = "#112233") -> ProjectClass:
    return ProjectClass(id=i, label_en=i.title(), label_es=i.upper(), color=color)


def project(schema_id="classify", version=2, classes=("a", "b", "c"), **kw) -> ProjectConfig:
    kw.setdefault("multi_label", (schema_id, version) == ("classify", 2))
    return ProjectConfig(project_id=uuid.uuid4(), name="p", schema_id=schema_id,
                         schema_version=version, classes=[cls(c) for c in classes], **kw)


# ------------------------------------------------------------------ classify@2 schema
@pytest.mark.parametrize("payload", [
    {"tags": ["a"]}, {"tags": ["a", "b"]}, {"tags": [f"t{i}" for i in range(50)]},
    {"tags": ["x" * 200]},
])
def test_classify2_valid(payload):
    validate_payload("classify", 2, payload)


@pytest.mark.parametrize("payload", [
    {}, {"tags": []}, {"tags": ["a", "a"]}, {"tags": [f"t{i}" for i in range(51)]},
    {"tags": [""]}, {"tags": ["x" * 201]}, {"tags": [1]}, {"tags": "a"}, {"tags": ["a"], "cls": "a"},
    {"cls": "a"}, {"tags": ["a\x00"]}, [], None,
])
def test_classify2_invalid(payload):
    with pytest.raises(InvalidPayload):
        validate_payload("classify", 2, payload)


def test_classify1_unchanged_and_not_cross_valid():
    validate_payload("classify", 1, {"cls": "a"})
    with pytest.raises(InvalidPayload):
        validate_payload("classify", 1, {"tags": ["a"]})


# ------------------------------------------------------------------ tags_jaccard
def test_tags_jaccard_registered_and_protocol():
    assert isinstance(TAGS, Comparer) and TAGS.name == "tags_jaccard" and TAGS.version == 1
    # classify_exact still there for classify@1
    assert get_comparer("classify_exact").compare({"cls": "a"}, {"cls": "a"}, {}) == (1.0, True)


@pytest.mark.parametrize("a,b,score,agreed", [
    (["a"], ["a"], 1.0, True),
    (["a", "b"], ["b", "a"], 1.0, True),                 # order ignored
    (["a"], ["b"], 0.0, False),
    (["a", "b", "c", "d"], ["a", "b", "c", "d", "e"], 0.8, True),   # 4/5 == 0.8 exactly -> agreed
    (["a", "b", "c"], ["a", "b", "c", "d"], 0.75, False),
    (["a", "b"], ["a", "c"], 1 / 3, False),
])
def test_tags_jaccard_scores_default_threshold(a, b, score, agreed):
    assert TAGS.compare({"tags": a}, {"tags": b}, {}) == (score, agreed)


def test_tags_jaccard_threshold_exactness():
    four_fifths = ({"tags": list("abcd")}, {"tags": list("abcde")})
    assert TAGS.compare(*four_fifths, {"jaccard_min": 0.8}) == (0.8, True)
    assert TAGS.compare(*four_fifths, {"jaccard_min": 0.8000000000000002})[1] is False
    three_quarters = ({"tags": list("abc")}, {"tags": list("abcd")})
    assert TAGS.compare(*three_quarters, {"jaccard_min": 0.75})[1] is True
    assert TAGS.compare(*three_quarters, {"jaccard_min": 0.7500000000000001})[1] is False
    # every k/n (n <= 20) that is a 2-digit decimal agrees at exactly that decimal written as text
    for n in range(1, 21):
        for k in range(1, n + 1):
            if (100 * k) % n:
                continue
            t = float(f"{100 * k // n / 100:.2f}")
            a = {"tags": [f"t{i}" for i in range(n)]}
            b = {"tags": [f"t{i}" for i in range(k)]}
            s, ok = TAGS.compare(a, b, {"jaccard_min": t})
            assert s == t and ok, (k, n)
    # the project default is 0.8 and a per-project value overrides it
    assert TAGS.compare(*three_quarters, {"jaccard_min": 0.7})[1] is True


def test_tags_jaccard_symmetric_bit_identical():
    pool = [f"t{i}" for i in range(7)]
    combos = [list(c) for r in (1, 2, 3, 5) for c in itertools.combinations(pool, r)]
    for a, b in itertools.product(combos[::3], combos[::5]):
        for p in ({}, {"jaccard_min": 0.5}, {"jaccard_min": 1.0}):
            x = TAGS.compare({"tags": a}, {"tags": b}, p)
            y = TAGS.compare({"tags": b}, {"tags": a}, p)
            assert x == y and repr(x[0]) == repr(y[0])
            assert 0.0 <= x[0] <= 1.0


def test_tags_jaccard_malformed_is_invalid_payload():
    for bad in ({}, {"tags": "a"}, {"tags": [1]}, [], None):
        with pytest.raises(InvalidPayload):
            TAGS.compare(bad, {"tags": ["a"]}, {})
    with pytest.raises(InvalidPayload):
        TAGS.compare({"tags": ["a"]}, {"tags": ["a"]}, {"jaccard_min": "x"})


# ------------------------------------------------------------------ validate_for_project
def test_validate_for_project_classes():
    p = project()
    validate_for_project(p, {"tags": ["a", "c"]})
    with pytest.raises(InvalidPayload, match="tags/1"):
        validate_for_project(p, {"tags": ["a", "zebra"]})
    p1 = project(version=1)
    validate_for_project(p1, {"cls": "b"})
    with pytest.raises(InvalidPayload, match="not a class"):
        validate_for_project(p1, {"cls": "B"})
    pb = project("bbox", 1, classes=("cow", "calf"))
    validate_for_project(pb, {"boxes": []})
    validate_for_project(pb, {"boxes": [{"x": 0, "y": 0, "w": 1, "h": 1, "cls": "calf"}]})
    with pytest.raises(InvalidPayload, match="boxes/1/cls"):
        validate_for_project(pb, {"boxes": [{"x": 0, "y": 0, "w": 1, "h": 1, "cls": "cow"},
                                            {"x": 0, "y": 0, "w": 1, "h": 1, "cls": "pig"}]})
    ps = project("segment", 1, classes=("graze",))
    with pytest.raises(InvalidPayload, match="segments/0/label"):
        validate_for_project(ps, {"segments": [{"start_ms": 0, "end_ms": 5, "label": "run"}]})
    validate_for_project(project("freeform", 1, classes=("x",)), {"text": "anything"})


def test_validate_for_project_no_classes_accepts_anything():
    for sid, v, payload in (("classify", 1, {"cls": "whatever"}), ("classify", 2, {"tags": ["q", "r"]}),
                            ("bbox", 1, {"boxes": [{"x": 0, "y": 0, "w": 1, "h": 1, "cls": "z"}]})):
        validate_for_project(project(sid, v, classes=()), payload)


def test_validate_for_project_single_choice_classify2():
    # check_project_config refuses this combination, but a row that has it is still enforced
    p = project(classes=("a", "b"), multi_label=False)
    validate_for_project(p, {"tags": ["a"]})
    with pytest.raises(InvalidPayload, match="single-choice"):
        validate_for_project(p, {"tags": ["a", "b"]})


def test_check_project_config_rules():
    check_project_config(project())
    check_project_config(project(version=1))
    check_project_config(project("bbox", 1))
    with pytest.raises(InvalidPayload):
        check_project_config(project(version=1, multi_label=True))
    with pytest.raises(InvalidPayload):
        check_project_config(project(version=2, multi_label=False))
    with pytest.raises(InvalidPayload):
        check_project_config(project("bbox", 1, multi_label=True))
    with pytest.raises(InvalidPayload):
        check_project_config(project("bbox", 2))
    with pytest.raises(InvalidPayload):
        check_project_config(project(class_examples={"nope": ClassExamples(positive=["k"])}))


def test_fix_allowed_only_off_for_single_choice_classification():
    assert fix_allowed(project(version=1)) is False
    for sid, v in (("classify", 2), ("bbox", 1), ("segment", 1), ("freeform", 1)):
        assert fix_allowed(project(sid, v)) is True


# ------------------------------------------------------------------ ProjectConfig / brief
def test_project_config_defaults_match_existing_rows():
    p = ProjectConfig(project_id=uuid.uuid4(), name="old", schema_id="bbox", schema_version=1)
    assert p.classes == [] and p.instructions_md == "" and p.multi_label is False
    assert p.status == "active" and p.config_version == 1 and p.class_examples == {}
    assert p.vendor is None and p.updated_at is None
    assert p.spot_check_rate == 0.10 and p.comparer_params == {}


def test_project_config_validation():
    with pytest.raises(ValidationError):
        project(classes=("a", "a"))
    with pytest.raises(ValidationError):
        ProjectClass(id="a", label_en="A", label_es="A", color="red")
    with pytest.raises(ValidationError):
        ProjectClass(id="", label_en="A", label_es="A", color="#000000")
    with pytest.raises(ValidationError):
        ProjectConfig(project_id=uuid.uuid4(), name="p", schema_id="bbox", schema_version=1,
                      status="paused")
    with pytest.raises(ValidationError):
        ClassExamples(positive=["1", "2", "3", "4"])
    # jsonb rows come back as plain dicts/lists
    p = ProjectConfig(project_id=uuid.uuid4(), name="p", schema_id="classify", schema_version=2,
                      multi_label=True,
                      classes=[{"id": "a", "label_en": "A", "label_es": "Á", "color": "#AABBCC"}],
                      class_examples={"a": {"positive": ["k1"], "negative": []}})
    assert p.classes[0].label_es == "Á" and p.class_examples["a"].positive == ["k1"]


def test_project_brief_from_config():
    p = project(version=1, classes=("x", "y"), instructions_md="# hi", config_version=3,
                multi_label=False, class_examples={"x": ClassExamples(positive=["ex/x1.jpg"])})
    b = project_brief(p)
    assert b.name == "p" and [c.id for c in b.classes] == ["x", "y"] and b.instructions_md == "# hi"
    assert b.config_version == 3 and b.multi_label is False and b.fix_allowed is False
    assert b.class_examples["x"].positive == ["ex/x1.jpg"]


# ------------------------------------------------------------------ Lease
def _lease(**kw) -> Lease:
    base = dict(task_ref="t" + "0" * 35, kind=TaskKind.REVIEW, project_id=uuid.uuid4(), lease_token=1,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                asset=AssetView(asset_id=uuid.uuid4(), media_type="image"), schema_id="bbox",
                schema_version=1)
    base.update(kw)
    return Lease(**base)


def test_label_under_review_is_always_an_object():
    assert _lease(label_under_review='{"boxes": []}').label_under_review == {"boxes": []}
    assert _lease(label_under_review=b'{"cls": "a"}').label_under_review == {"cls": "a"}
    assert _lease(label_under_review={"cls": "a"}).label_under_review == {"cls": "a"}
    assert _lease().label_under_review is None
    with pytest.raises(ValidationError):
        _lease(label_under_review='["not", "an", "object"]')
    j = _lease(label_under_review='{"tags": ["a"]}').model_dump(mode="json")
    assert j["label_under_review"] == {"tags": ["a"]}


def test_lease_project_defaults_to_empty_brief():
    assert _lease().project == ProjectBrief()


# ------------------------------------------------------------------ presign TTL (decisions.md #50)
def test_lease_presign_ttl_outlives_lease():
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    for secs in (1, 299, 600, 3600):
        ttl = lease_presign_ttl(_lease(expires_at=now + timedelta(seconds=secs)), now)
        assert ttl >= secs + 60 and ttl >= PRESIGN_EXPIRY_S
    assert lease_presign_ttl(_lease(expires_at=now - timedelta(seconds=5)), now) == PRESIGN_EXPIRY_S
    assert lease_presign_ttl(_lease(expires_at=now + timedelta(days=30)), now) == 7 * 24 * 3600


def test_presign_lease_signs_for_the_lease_length_including_class_examples():
    lease = _lease(expires_at=datetime.now(timezone.utc) + timedelta(seconds=1800),
                   asset=AssetView(asset_id=uuid.uuid4(), media_type="image", thumb_url="thumbs/a.jpg",
                                   media_url="https://cdn/x.jpg"),
                   project=ProjectBrief(class_examples={"cow": ClassExamples(
                       positive=["ex/cow1.jpg", "https://cdn/c.jpg"], negative=["ex/not.jpg"])}))
    out = presign_lease(lease, Settings())
    thumb = parse_qs(urlparse(out.asset.thumb_url).query)
    assert int(thumb["X-Amz-Expires"][0]) >= 1800
    assert out.asset.media_url == "https://cdn/x.jpg"
    ex = out.project.class_examples["cow"]
    assert ex.positive[1] == "https://cdn/c.jpg"
    for u in (ex.positive[0], ex.negative[0]):
        assert u.startswith("http") and int(parse_qs(urlparse(u).query)["X-Amz-Expires"][0]) >= 1800
    # custom signer hook keeps its signature
    out2 = presign_lease(lease, Settings(), fn=lambda k: "S:" + k)
    assert out2.asset.thumb_url == "S:thumbs/a.jpg" and \
        out2.project.class_examples["cow"].negative == ["S:ex/not.jpg"]


# ------------------------------------------------------------------ fakes over HTTP
W = str(uuid.uuid4())


@pytest.fixture
def fake_client():
    svc = make_fake_services()
    app = create_app(Settings(), services=svc)
    return svc, httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                  base_url="http://t")


@pytest.mark.asyncio(loop_scope="session")
async def test_fake_lease_carries_brief_and_checks_classes(fake_client):
    svc, c = fake_client
    lease = svc.engine.add_task(schema_id="classify", schema_version=2)
    r = await c.post("/v1/tasks/claim", json={"project_id": str(lease.project_id)},
                     headers={"X-Worker-Id": W})
    j = r.json()
    assert r.status_code == 200 and j["schema_id"] == "classify" and j["schema_version"] == 2
    assert j["project"]["multi_label"] is True and j["project"]["fix_allowed"] is True
    assert {c_["id"] for c_ in j["project"]["classes"]} >= {"healthy", "lame"}
    assert all(set(c_) == {"id", "label_en", "label_es", "color"} for c_ in j["project"]["classes"])
    body = {"lease_token": j["lease_token"], "schema_id": "classify", "schema_version": 2}
    bad = await c.post(f"/v1/tasks/{j['task_ref']}/submit", json={**body, "payload": {"tags": ["zebra"]}},
                       headers={"X-Worker-Id": W, "Idempotency-Key": "a"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "INVALID_PAYLOAD"
    ok = await c.post(f"/v1/tasks/{j['task_ref']}/submit", json={**body, "payload": {"tags": ["lame"]}},
                      headers={"X-Worker-Id": W, "Idempotency-Key": "b"})
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio(loop_scope="session")
async def test_fake_classify1_brief_disallows_fix(fake_client):
    svc, c = fake_client
    svc.engine.add_task(schema_id="classify", schema_version=1, kind=TaskKind.LABEL)
    r = await c.post("/v1/tasks/claim", json={"project_id": str(uuid.UUID(int=1))},
                     headers={"X-Worker-Id": W})
    assert r.json()["project"]["fix_allowed"] is False and r.json()["project"]["multi_label"] is False
