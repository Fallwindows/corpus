"""Shapes A (adaptive stop) and B (ramp 10x then drop), tiny durations, against the fake API."""
import csv
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _run(exp, args, fake_api, results_dir, tmp_path):
    bytes_f, free_f = tmp_path / "bytes", tmp_path / "free"
    bytes_f.write_text("1016105148416")
    free_f.write_text("400000000000")
    env = dict(os.environ, PYTHONPATH=str(REPO), CORPUS_RESULTS_DIR=str(results_dir),
               CORPUS_DG_FAKE_BYTES_FILE=str(bytes_f), CORPUS_DG_FAKE_FREE_FILE=str(free_f),
               CORPUS_DG_INTERVAL_S="1", CORPUS_DG_STOP_CMD=f"touch {tmp_path / 'STOP_CALLED'}",
               CORPUS_RECORDER_KUBECTL="0", CORPUS_RECORDER_DB="0")
    subprocess.run([sys.executable, "-m", "stress.diskguard", "baseline"], env=env, cwd=REPO, check=True,
                   capture_output=True)
    r = subprocess.run([sys.executable, "-m", "stress.run_experiment", exp, "--base-url", fake_api,
                        "--pool-labelers", "30", "--pool-reviewers", "4", "--pool-admins", "1",
                        "--weights", "8,1,1", "--think-ms", "10", *args],
                       env=env, cwd=REPO, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:]
    rd = sorted((results_dir / exp).iterdir())[-1]
    assert not (tmp_path / "STOP_CALLED").exists()
    return rd


def test_experiment_a_stops_adaptively(fake_api, results_dir, tmp_path):
    rd = _run("A", ["--start-users", "4", "--step-users", "4", "--step-s", "6", "--max-steps", "6",
                    "--stop-p99-ms", "0.5"], fake_api, results_dir, tmp_path)
    log = (rd / "shape_log.csv").read_text()
    assert ",STOP," in log and "p99" in log
    assert json.loads((rd / "summary.json").read_text())["stop_note"]
    stages = {r["stage"] for r in csv.DictReader(open(rd / "timeseries.csv"))}
    assert any(s.startswith("step1") for s in stages) and not any(s.startswith("step6") for s in stages)


def test_experiment_b_ramps_10x_then_drops(fake_api, results_dir, tmp_path):
    rd = _run("B", ["--start-users", "2", "--ramp-steps", "2", "--step-s", "3", "--hold-s", "3",
                    "--peak-hold-s", "4", "--cool-s", "6"], fake_api, results_dir, tmp_path)
    rows = list(csv.DictReader(open(rd / "timeseries.csv")))
    stages = [r["stage"] for r in rows]
    assert stages.index("peak") < stages.index("drop")
    assert max(int(r["users_target"]) for r in rows if r["users_target"]) == 20
    assert rows[-1]["users_target"] in ("0", "2")
    users = [int(r["users"]) for r in rows if r["users"]]
    assert max(users) >= 15 and users[-1] <= 5, "users must ramp to ~peak and drop back"


def test_multiprocess_disjoint_workers_and_users_not_double_counted(fake_api, results_dir, tmp_path):
    rd = _run("F", ["--users", "8", "--duration", "10", "--processes", "2", "--weights", "8,1,1"],
              fake_api, results_dir, tmp_path)
    acks = [json.loads(x) for x in open(rd / "acks.jsonl")]
    by_pid = {}
    for a in acks:
        by_pid.setdefault(a["pid"], set()).add(a["worker_id"])
    labelers = {pid: ws for pid, ws in by_pid.items()}
    assert len(labelers) >= 2, f"expected acks from 2 locust worker processes, got {list(by_pid)}"
    pids = list(labelers)
    assert not (labelers[pids[0]] & labelers[pids[1]]), "worker ids must be disjoint across processes"
    assert len(list((rd / "request_bins").glob("bins-*.jsonl"))) == 2   # master writes none
    rows = list(csv.DictReader(open(rd / "timeseries.csv")))
    assert max(int(r["users"]) for r in rows if r["users"]) <= 8, "master user_count must not be double counted"
