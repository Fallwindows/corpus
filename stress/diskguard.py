"""SSD write guard (docs/contracts/ssd-budget.md is normative).

    python -m stress.diskguard baseline
    python -m stress.diskguard run --phase <name> -- <cmd...>
    python -m stress.diskguard status
    python -m stress.diskguard clear-pause     # only after the USER has said "continue"

Exit codes of `run`: the child's own code; 3 = soft cap (child group SIGTERMed, DISKGUARD_PAUSED
written); 4 = hard ceiling / free-space floor (also `docker compose -p corpusplat stop`);
2 = guard misuse (no baseline, paused, bad args).

All caps are compared against the DELTA from the baseline file (never the raw device counter).

Environment overrides (tests only, except CORPUS_RESULTS_DIR):
  CORPUS_RESULTS_DIR          results dir (default <repo>/stress/results)
  CORPUS_DG_INTERVAL_S        sampling period, default 10
  CORPUS_DG_SOFT_BYTES        default 2.5e12     CORPUS_DG_HARD_BYTES  default 2.9e12  (user: never exceed 3 TB)
  CORPUS_DG_MIN_FREE_BYTES    default 100e9
  CORPUS_DG_FAKE_BYTES_FILE   file holding the raw "Bytes (Write)" integer (replaces ioreg)
  CORPUS_DG_FAKE_FREE_FILE    file holding free bytes (replaces df)
  CORPUS_DG_STOP_CMD          hard-stop command, default "docker compose -p corpusplat stop"
  CORPUS_DG_GRACE_S           SIGTERM -> SIGKILL grace, default 15
"""
from __future__ import annotations

import argparse
import csv
import datetime as _dt
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXIT_PAUSED, EXIT_HARD, EXIT_MISUSE = 3, 4, 2
LEDGER_COLUMNS = ["ts", "cumulative_bytes_since_baseline", "free_bytes", "phase"]
_WRITE_RE = re.compile(r'"Bytes \(Write\)"\s*=\s*(\d+)')


def results_dir() -> Path:
    p = Path(os.environ.get("CORPUS_RESULTS_DIR") or REPO_ROOT / "stress" / "results")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _envf(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def caps() -> dict:
    return {
        "soft": int(_envf("CORPUS_DG_SOFT_BYTES", 2.5e12)),
        "hard": int(_envf("CORPUS_DG_HARD_BYTES", 2.9e12)),
        "min_free": int(_envf("CORPUS_DG_MIN_FREE_BYTES", 100e9)),
        "interval": _envf("CORPUS_DG_INTERVAL_S", 10),
        "grace": _envf("CORPUS_DG_GRACE_S", 15),
    }


# ------------------------------------------------------------------ byte sources
def read_bytes_written() -> int:
    """Largest "Bytes (Write)" over IOBlockStorageDriver (the internal SSD). Write bytes only."""
    fake = os.environ.get("CORPUS_DG_FAKE_BYTES_FILE")
    if fake:
        return int(Path(fake).read_text().strip())
    out = subprocess.run(["ioreg", "-rc", "IOBlockStorageDriver", "-d", "1"],
                         capture_output=True, text=True, timeout=20, check=True).stdout
    vals = [int(m) for m in _WRITE_RE.findall(out)]
    if not vals:
        raise RuntimeError("no 'Bytes (Write)' in ioreg output")
    return max(vals)


def read_free_bytes() -> int:
    fake = os.environ.get("CORPUS_DG_FAKE_FREE_FILE")
    if fake:
        return int(Path(fake).read_text().strip())
    out = subprocess.run(["df", "-k", "/"], capture_output=True, text=True, timeout=20, check=True).stdout
    return int(out.strip().splitlines()[-1].split()[3]) * 1024


def load_baseline() -> dict | None:
    f = results_dir() / "disk_baseline.json"
    return json.loads(f.read_text()) if f.exists() else None


def delta_since_baseline(raw: int, baseline: dict) -> int:
    # Counter going backwards (reboot / device swap) must not disable the guard: clamp to 0.
    return max(0, raw - int(baseline["ssd_bytes_written"]))


def classify(delta: int, free: int, c: dict | None = None) -> str:
    """'ok' | 'soft' | 'hard' for one sample."""
    c = c or caps()
    if delta >= c["hard"] or free < c["min_free"]:
        return "hard"
    if delta >= c["soft"]:
        return "soft"
    return "ok"


# ------------------------------------------------------------------ ledger
def append_ledger(ts: float, delta: int, free: int, phase: str) -> None:
    f = results_dir() / "disk_ledger.csv"
    if not f.exists():
        try:  # exclusive create so two concurrent guards write one header
            with open(f, "x", newline="") as fh:
                csv.writer(fh).writerow(LEDGER_COLUMNS)
        except FileExistsError:
            pass
    line = f"{ts:.3f},{delta},{free},{phase}\n"
    fd = os.open(f, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)


# ------------------------------------------------------------------ commands
def cmd_baseline(_args) -> int:
    f = results_dir() / "disk_baseline.json"
    if f.exists():
        print(f"REFUSING: {f} already exists; the baseline is written once and never overwritten.",
              file=sys.stderr)
        return EXIT_MISUSE
    data = {"taken_at": _dt.datetime.now().astimezone().isoformat(),
            "ssd_bytes_written": read_bytes_written(), "free_bytes": read_free_bytes()}
    with open(f, "x") as fh:
        json.dump(data, fh, indent=2)
    print(json.dumps(data))
    return 0


def _kill_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_group(proc: subprocess.Popen, grace: float) -> None:
    """SIGTERM the child's own process group, SIGKILL it after `grace`. Only OUR group."""
    pgid = proc.pid  # start_new_session => pgid == pid
    _kill_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()  # reap the leader so the group can disappear
        if not _group_alive(pgid) or (proc.returncode is not None and not _group_alive(pgid)):
            return
        time.sleep(0.1)
    _kill_group(pgid, signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def cmd_run(args) -> int:
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("usage: diskguard run --phase NAME -- <cmd...>", file=sys.stderr)
        return EXIT_MISUSE
    base = load_baseline()
    if base is None:
        print("REFUSING: no disk_baseline.json (run `diskguard baseline` once).", file=sys.stderr)
        return EXIT_MISUSE
    paused = results_dir() / "DISKGUARD_PAUSED"
    if paused.exists():
        print(f"REFUSING: {paused} exists. Ask the user, then `diskguard clear-pause`.", file=sys.stderr)
        return EXIT_MISUSE
    c = caps()
    phase = args.phase

    proc = subprocess.Popen(cmd, start_new_session=True)
    got_signal: list[int] = []

    def _fwd(signum, _frame):
        got_signal.append(signum)

    old = {s: signal.signal(s, _fwd) for s in (signal.SIGINT, signal.SIGTERM)}
    fails = 0
    exit_code: int | None = None
    try:
        next_t = 0.0
        while True:
            if got_signal:
                _terminate_group(proc, c["grace"])
                exit_code = 128 + got_signal[0]
                break
            now = time.monotonic()
            if now >= next_t:
                next_t = now + c["interval"]
                try:
                    delta = delta_since_baseline(read_bytes_written(), base)
                    free = read_free_bytes()
                    fails = 0
                except Exception as e:  # fail closed: a blind guard is not a guard
                    fails += 1
                    print(f"diskguard: sample failed ({fails}): {e}", file=sys.stderr)
                    if fails >= 6:
                        _write_paused(f"byte source unreadable x{fails}", None, None, phase)
                        _terminate_group(proc, c["grace"])
                        exit_code = EXIT_PAUSED
                        break
                else:
                    append_ledger(time.time(), delta, free, phase)
                    verdict = classify(delta, free, c)
                    if verdict != "ok":
                        _write_paused(verdict, delta, free, phase)
                        print(f"diskguard: {verdict.upper()} limit hit (delta={delta} free={free}); "
                              "stopping", file=sys.stderr)
                        if verdict == "hard":
                            stop = shlex.split(os.environ.get("CORPUS_DG_STOP_CMD",
                                                              "docker compose -p corpusplat stop"))
                            try:
                                subprocess.run(stop, timeout=300)
                            except Exception as e:
                                print(f"diskguard: stop command failed: {e}", file=sys.stderr)
                        _terminate_group(proc, c["grace"])
                        exit_code = EXIT_HARD if verdict == "hard" else EXIT_PAUSED
                        break
            try:
                rc = proc.wait(timeout=min(0.2, c["interval"]))
            except subprocess.TimeoutExpired:
                continue
            # child ended on its own: reap stragglers in its group, write a final ledger line
            _kill_group(proc.pid, signal.SIGTERM)
            try:
                append_ledger(time.time(), delta_since_baseline(read_bytes_written(), base),
                              read_free_bytes(), phase)
            except Exception:
                pass
            exit_code = rc if rc >= 0 else 128 - rc
            break
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    return exit_code if exit_code is not None else 0


def _write_paused(reason, delta, free, phase) -> None:
    (results_dir() / "DISKGUARD_PAUSED").write_text(json.dumps(
        {"at": time.time(), "reason": reason, "cumulative_bytes_since_baseline": delta,
         "free_bytes": free, "phase": phase,
         "action": "ASK THE USER before continuing; then `python -m stress.diskguard clear-pause`"}, indent=2))


def cmd_status(_args) -> int:
    base = load_baseline()
    c = caps()
    out: dict = {"baseline": base, "caps": c, "paused": (results_dir() / "DISKGUARD_PAUSED").exists()}
    if base:
        try:
            raw, free = read_bytes_written(), read_free_bytes()
            d = delta_since_baseline(raw, base)
            out.update(raw_bytes_written=raw, cumulative_bytes_since_baseline=d, free_bytes=free,
                       verdict=classify(d, free, c), pct_of_soft_cap=round(100 * d / c["soft"], 2))
        except Exception as e:
            out["error"] = str(e)
    led = results_dir() / "disk_ledger.csv"
    if led.exists():
        out["last_ledger_line"] = led.read_text().strip().splitlines()[-1]
    print(json.dumps(out, indent=2))
    return 0


def cmd_clear_pause(_args) -> int:
    (results_dir() / "DISKGUARD_PAUSED").unlink(missing_ok=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="stress.diskguard")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("baseline").set_defaults(fn=cmd_baseline)
    r = sub.add_parser("run")
    r.add_argument("--phase", required=True)
    r.add_argument("command", nargs=argparse.REMAINDER)
    r.set_defaults(fn=cmd_run)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("clear-pause").set_defaults(fn=cmd_clear_pause)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
