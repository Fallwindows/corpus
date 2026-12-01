import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _free_port():
    for p in range(16810, 16820):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    pytest.skip("no free port in 16810-16819")


@pytest.fixture
def results_dir(tmp_path):
    d = tmp_path / "results"
    d.mkdir()
    return d


@pytest.fixture
def dg_env(tmp_path, results_dir):
    """Diskguard env with a fake byte source: raw counter starts HIGH (like the real 1e12 baseline)."""
    bytes_f, free_f = tmp_path / "bytes", tmp_path / "free"
    bytes_f.write_text("1016105148416")
    free_f.write_text("400000000000")
    env = dict(os.environ, PYTHONPATH=str(REPO), CORPUS_RESULTS_DIR=str(results_dir),
               CORPUS_DG_FAKE_BYTES_FILE=str(bytes_f), CORPUS_DG_FAKE_FREE_FILE=str(free_f),
               CORPUS_DG_INTERVAL_S="0.3", CORPUS_DG_GRACE_S="3",
               CORPUS_DG_STOP_CMD=f"touch {tmp_path / 'STOP_CALLED'}")
    env["bytes_f"], env["free_f"] = str(bytes_f), str(free_f)
    return env


@pytest.fixture
def fake_api(tmp_path):
    port = _free_port()
    env = dict(os.environ, PYTHONPATH=str(REPO), FAKE_LEASE_S="1.5", FAKE_TASKS="2000")
    log = open(tmp_path / "fake_api.log", "wb")
    p = subprocess.Popen([sys.executable, "-m", "stress.tests.fake_api", "--port", str(port)], env=env,
                         cwd=REPO, stdout=log, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        p.kill()
        pytest.fail("fake api did not start")
    yield url
    p.terminate()
    p.wait(10)
