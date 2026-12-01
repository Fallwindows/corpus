import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from stress import diskguard as DG

REPO = Path(__file__).resolve().parents[2]


def dg(env, *args, timeout=60, **kw):
    e = {k: v for k, v in env.items() if k not in ("bytes_f", "free_f")}
    return subprocess.run([sys.executable, "-m", "stress.diskguard", *args], env=e, cwd=REPO,
                          capture_output=True, text=True, timeout=timeout, **kw)


def popen_dg(env, *args):
    e = {k: v for k, v in env.items() if k not in ("bytes_f", "free_f")}
    return subprocess.Popen([sys.executable, "-m", "stress.diskguard", *args], env=e, cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def results(env):
    return Path(env["CORPUS_RESULTS_DIR"])


def make_baseline(env):
    r = dg(env, "baseline")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_baseline_written_once_and_never_overwritten(dg_env):
    b = make_baseline(dg_env)
    assert b["ssd_bytes_written"] == 1016105148416
    before = (results(dg_env) / "disk_baseline.json").read_text()
    Path(dg_env["bytes_f"]).write_text("5")
    r = dg(dg_env, "baseline")
    assert r.returncode == 2 and "REFUSING" in r.stderr
    assert (results(dg_env) / "disk_baseline.json").read_text() == before


def test_real_repo_baseline_is_not_touched():
    # the committed baseline must exist and a second `baseline` against the default dir must refuse
    env = {k: v for k, v in os.environ.items() if k != "CORPUS_RESULTS_DIR"}
    env["PYTHONPATH"] = str(REPO)
    if not (REPO / "stress/results/disk_baseline.json").exists():
        pytest.skip("no baseline in this checkout")
    r = subprocess.run([sys.executable, "-m", "stress.diskguard", "baseline"], env=env, cwd=REPO,
                       capture_output=True, text=True)
    assert r.returncode == 2


def test_run_requires_baseline(dg_env):
    r = dg(dg_env, "run", "--phase", "t", "--", "true")
    assert r.returncode == 2 and "baseline" in r.stderr


def test_normal_exit_propagates_code_and_writes_ledger_with_delta_not_raw(dg_env):
    make_baseline(dg_env)
    Path(dg_env["bytes_f"]).write_text(str(1016105148416 + 12345))  # raw counter is ~1e12: must NOT trip hard
    r = dg(dg_env, "run", "--phase", "unit", "--", sys.executable, "-c", "import time,sys; time.sleep(0.8); sys.exit(7)")
    assert r.returncode == 7, r.stderr
    rows = (results(dg_env) / "disk_ledger.csv").read_text().strip().splitlines()
    assert rows[0] == "ts,cumulative_bytes_since_baseline,free_bytes,phase"
    assert len(rows) >= 2 and all(ln.split(",")[3] == "unit" for ln in rows[1:])
    assert rows[1].split(",")[1] == "12345"
    assert not (results(dg_env) / "DISKGUARD_PAUSED").exists()


CHILD = """
import os, subprocess, sys, time
gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
open(sys.argv[1], 'w').write(str(gc.pid))
time.sleep(120)
"""


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _bump_later(env, value, delay=1.0):
    threading.Timer(delay, lambda: Path(env["bytes_f"]).write_text(str(value))).start()


def test_soft_cap_sigterms_child_group_and_pauses(dg_env, tmp_path):
    make_baseline(dg_env)
    dg_env.update(CORPUS_DG_SOFT_BYTES="1000", CORPUS_DG_HARD_BYTES="10000000")
    pidf = tmp_path / "gc.pid"
    _bump_later(dg_env, 1016105148416 + 5000)
    r = dg(dg_env, "run", "--phase", "soft", "--", sys.executable, "-c", CHILD, str(pidf), timeout=60)
    assert r.returncode == 3, r.stderr
    assert (results(dg_env) / "DISKGUARD_PAUSED").exists()
    assert not (tmp_path / "STOP_CALLED").exists()          # soft cap must not stop containers
    gc = int(pidf.read_text())
    time.sleep(0.5)
    assert not alive(gc), "grandchild in the child's process group must be terminated"
    # while paused the guard refuses to run again
    assert dg(dg_env, "run", "--phase", "x", "--", "true").returncode == 2
    assert dg(dg_env, "clear-pause").returncode == 0
    # still over the soft cap: the guard trips again on its first sample, even for `true`
    assert dg(dg_env, "run", "--phase", "x", "--", sys.executable, "-c", "import time; time.sleep(5)").returncode == 3
    dg(dg_env, "clear-pause")
    dg_env["CORPUS_DG_SOFT_BYTES"] = "100000"   # the user raised the cap
    assert dg(dg_env, "run", "--phase", "x", "--", "true").returncode == 0


def test_hard_ceiling_stops_containers_and_exit_4(dg_env, tmp_path):
    make_baseline(dg_env)
    dg_env.update(CORPUS_DG_SOFT_BYTES="1000", CORPUS_DG_HARD_BYTES="2000")
    pidf = tmp_path / "gc.pid"
    _bump_later(dg_env, 1016105148416 + 9000)
    r = dg(dg_env, "run", "--phase", "hard", "--", sys.executable, "-c", CHILD, str(pidf))
    assert r.returncode == 4, r.stderr
    assert (tmp_path / "STOP_CALLED").exists()
    assert (results(dg_env) / "DISKGUARD_PAUSED").exists()
    time.sleep(0.5)
    assert not alive(int(pidf.read_text()))


def test_free_space_floor_is_hard(dg_env, tmp_path):
    make_baseline(dg_env)
    dg_env.update(CORPUS_DG_MIN_FREE_BYTES="100000000000")
    Path(dg_env["free_f"]).write_text("50000000000")
    r = dg(dg_env, "run", "--phase", "free", "--", sys.executable, "-c", "import time; time.sleep(60)")
    assert r.returncode == 4
    assert (tmp_path / "STOP_CALLED").exists()


def test_counter_going_backwards_is_clamped(dg_env):
    make_baseline(dg_env)
    Path(dg_env["bytes_f"]).write_text("100")
    r = dg(dg_env, "run", "--phase", "back", "--", "true")
    assert r.returncode == 0
    assert (results(dg_env) / "disk_ledger.csv").read_text().strip().splitlines()[1].split(",")[1] == "0"


def test_sigterm_to_guard_is_forwarded_to_child_group(dg_env, tmp_path):
    make_baseline(dg_env)
    pidf = tmp_path / "gc.pid"
    p = popen_dg(dg_env, "run", "--phase", "sig", "--", sys.executable, "-c", CHILD, str(pidf))
    for _ in range(100):
        if pidf.exists():
            break
        time.sleep(0.1)
    p.send_signal(signal.SIGTERM)
    assert p.wait(30) == 128 + signal.SIGTERM
    time.sleep(0.5)
    assert not alive(int(pidf.read_text()))


def test_unreadable_byte_source_fails_closed(dg_env):
    make_baseline(dg_env)
    dg_env["CORPUS_DG_FAKE_BYTES_FILE"] = "/nonexistent/bytes"
    r = dg(dg_env, "run", "--phase", "blind", "--", sys.executable, "-c", "import time; time.sleep(60)", timeout=60)
    assert r.returncode == 3


def test_status_and_classify(dg_env):
    make_baseline(dg_env)
    out = json.loads(dg(dg_env, "status").stdout)
    assert out["verdict"] == "ok" and out["cumulative_bytes_since_baseline"] == 0
    c = {"soft": 10, "hard": 20, "min_free": 5}
    assert DG.classify(9, 100, c) == "ok" and DG.classify(10, 100, c) == "soft"
    assert DG.classify(20, 100, c) == "hard" and DG.classify(0, 4, c) == "hard"


def test_real_ioreg_reader_is_write_bytes():
    if not Path("/usr/sbin/ioreg").exists():
        pytest.skip("no ioreg")
    os.environ.pop("CORPUS_DG_FAKE_BYTES_FILE", None)
    assert DG.read_bytes_written() > 0
