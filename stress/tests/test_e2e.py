"""End-to-end: run_experiment (F, 25 s) -> diskguard -> recorder + locust against the fake API."""
import csv
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from stress import common as C
from stress import recorder
from stress.recorder import TS_COLUMNS

REPO = Path(__file__).resolve().parents[2]


def http_json(url, method="GET", body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=5))


def test_payload_generators_valid_and_deterministic():
    for sid in ("bbox", "classify", "segment", "freeform"):
        a = C.make_payload(sid, "asset-1")
        assert a == C.make_payload(sid, "asset-1")
        assert C.make_payload(sid, "asset-1", disagree=True) != a
    assert set(C.make_payload("bbox", "x")["boxes"][0]) == {"x", "y", "w", "h", "cls"}
    assert set(C.make_payload("segment", "x")["segments"][0]) == {"start_ms", "end_ms", "label"}
    assert C.canonical_hash({"a": 1, "b": 2}) == C.canonical_hash({"b": 2, "a": 1})


def test_histogram_percentiles():
    h = {}
    for ms in range(1, 101):
        b = C.hist_bucket(ms)
        h[b] = h.get(b, 0) + 1
    assert 45 < C.hist_percentile(h, 0.5) < 56
    assert 90 < C.hist_percentile(h, 0.99) < 108


def test_experiment_f_end_to_end(fake_api, results_dir, tmp_path):
    bytes_f, free_f = tmp_path / "bytes", tmp_path / "free"
    bytes_f.write_text("1016105148416")
    free_f.write_text("400000000000")
    env = dict(os.environ, PYTHONPATH=str(REPO), CORPUS_RESULTS_DIR=str(results_dir),
               CORPUS_DG_FAKE_BYTES_FILE=str(bytes_f), CORPUS_DG_FAKE_FREE_FILE=str(free_f),
               CORPUS_DG_INTERVAL_S="1", CORPUS_DG_STOP_CMD=f"touch {tmp_path / 'STOP_CALLED'}",
               CORPUS_RECORDER_KUBECTL="0", CORPUS_RECORDER_DB="0")
    assert subprocess.run([sys.executable, "-m", "stress.diskguard", "baseline"], env=env, cwd=REPO).returncode == 0

    # inject a burst of 503s mid-run: the harness must retry with the SAME idempotency key
    threading.Timer(7, lambda: http_json(fake_api + "/_fake/cutoff", "POST", {"n": 6})).start()
    for t in (8, 10, 12, 14, 16):
        threading.Timer(t, lambda: http_json(fake_api + "/_fake/inject", "POST",
                                             {"fail_next": 12, "status": 503})).start()

    r = subprocess.run(
        [sys.executable, "-m", "stress.run_experiment", "F", "--base-url", fake_api, "--users", "12",
         "--duration", "22", "--pool-labelers", "20", "--pool-reviewers", "6", "--pool-admins", "1",
         "--weights", "6,3,1", "--think-ms", "40", "--disagree", "0.3", "--p-late", "0.05", "--p-double", "0.05",
         "--p-replay", "0.1", "--p-release", "0.05", "--reject-rate", "0.3"],
        env=env, cwd=REPO, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]

    runs = sorted((results_dir / "F").iterdir())
    assert len(runs) == 1
    rd = runs[0]
    for name in ("acks.jsonl", "timeseries.csv", "timeseries_infra.csv", "run_meta.json", "summary.json",
                 "locust_stats.csv", "locust_stats_history.csv", "locust_failures.csv", "shape_log.csv"):
        assert (rd / name).exists(), f"missing {name}: {sorted(p.name for p in rd.iterdir())}"
    assert list((rd / "request_bins").glob("bins-*.jsonl"))

    # ---- acks: I1 evidence. Every acked id really exists in the (fake) server.
    acks = [json.loads(ln) for ln in (rd / "acks.jsonl").read_text().splitlines()]
    assert len(acks) > 100
    ids = http_json(fake_api + "/_fake/ids")
    kinds = {a["kind"] for a in acks}
    assert {"submit", "review", "release"} <= kinds or {"submit", "release"} <= kinds
    for a in acks:
        assert 200 <= a["http_status"] < 300 and a["worker_id"] and a["idem_key"]
        if a["kind"] == "submit" and a.get("label_id"):
            assert a["label_id"] in ids["label_ids"], "acked label missing on server (I1)"
            assert a["lease_token"] and a["next_state"] and a["response_hash"]
        if a["kind"] == "review":
            assert a["review_id"] in ids["review_ids"]
    assert any(a["is_retry"] for a in acks if a["kind"] == "submit"), "no replay/retry acked"
    assert any(a["attempt"] > 1 for a in acks), "503s must be retried with the same key and acked after receipt"
    reps = [a for a in acks if a.get("is_retry") and a["attempt"] == 1]
    assert all(a["replay_header"] for a in reps), "client-side replay must see Idempotent-Replay"
    # a replay's body hash equals the first ack for the same key
    first = {}
    for a in acks:
        if a["kind"] == "submit" and a["label_id"]:
            k = (a["worker_id"], a["idem_key"])
            first.setdefault(k, a["response_hash"])
            assert first[k] == a["response_hash"]
    assert any(a["deliberate"] == "double" for a in acks)

    # ---- timeseries
    rows = list(csv.DictReader(open(rd / "timeseries.csv")))
    assert list(rows[0].keys()) == TS_COLUMNS
    assert len(rows) >= 20
    assert sum(float(x["req_s"]) for x in rows) > 300
    assert any(x["p99_ms"] for x in rows) and any(x["users"] and int(x["users"]) > 0 for x in rows)
    assert any("503" in x["err_by_code"] for x in rows), "injected 503s should show as error codes"
    assert all(x["loadavg_1m"] for x in rows[2:-1])
    assert any(x["shards"] == "1" for x in rows), "shards via /v1/admin/routing"
    assert sum(int(x["acks_s"]) for x in rows) == len(acks) and sum(int(x["claim_empty_s"]) for x in rows) >= 0
    assert not any("403" in x["err_by_code"] for x in rows), "ladder 403s are expected, not errors"
    assert sum(int(x["neg_s"]) for x in rows) > 0
    assert any(x["ssd_bytes_since_baseline"] == "0" for x in rows)
    assert all(x["api_pods"] == "" for x in rows), "no kubectl and no pids: blank, not a crash"
    assert any(x["stage"].startswith("const") for x in rows)

    # ---- derived
    s = json.loads((rd / "summary.json").read_text())
    assert s["blocked_workers"] >= 1, "cut-off workers must be detected and rotated"
    assert s["double_label"]["label_submits"] > 50 and 0 < s["double_label"]["rate"] < 0.4
    meta = json.loads((rd / "run_meta.json").read_text())
    assert meta["git_sha"] and meta["host"]["cpu_count"] and meta["plan"]["stages"]
    ledger = (results_dir / "disk_ledger.csv").read_text().strip().splitlines()
    assert ledger[0].startswith("ts,cumulative") and len(ledger) >= 5 and "exp-F" in ledger[1]
    assert not (results_dir / "DISKGUARD_PAUSED").exists()
    assert "VIOLATION" not in (rd / "locust.log").read_text(), (rd / "locust.log").read_text()[-3000:]


def test_recorder_merge_without_infra_sources(tmp_path):
    rd = tmp_path / "r"
    (rd / "request_bins").mkdir(parents=True)
    now = int(time.time())
    (rd / "request_bins" / "bins-1.jsonl").write_text(
        json.dumps({"sec": now, "pid": 1, "users": 3, "n": 10, "ok": 8, "neg": 1, "err": 1,
                    "codes": {"503": 1}, "hist": {str(C.hist_bucket(20)): 10}}) + "\n{torn")
    out = recorder.merge(rd)
    rows = list(csv.DictReader(open(out)))
    assert rows[0]["req_s"] == "10" and rows[0]["err_by_code"] == '{"503": 1}' and rows[0]["users"] == "3"
    assert 18 < float(rows[0]["p99_ms"]) < 22


def test_recorder_pid_fallback_and_bogus_kube_context(tmp_path):
    rd = tmp_path / "r"
    env = dict(os.environ, PYTHONPATH=str(REPO), CORPUS_KUBE_CONTEXT="no-such-context-xyz",
               CORPUS_RECORDER_DB="0", CORPUS_RESULTS_DIR=str(tmp_path / "res"))
    env.pop("CORPUS_RECORDER_KUBECTL", None)
    p = subprocess.Popen([sys.executable, "-m", "stress.recorder", "run", "--run-dir", str(rd),
                          "--api-pids", f"{os.getpid()},999999"], env=env, cwd=REPO)
    time.sleep(4.5)
    p.terminate()
    assert p.wait(20) == 0
    rows = list(csv.DictReader(open(rd / "timeseries.csv")))
    assert len(rows) >= 3 and all(r["api_pods"] == "1" for r in rows), rows[:2]
    assert list(rows[0].keys()) == TS_COLUMNS
