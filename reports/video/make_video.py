#!/usr/bin/env python
"""Build reports/corpus-stress-demo.mp4. Frames are piped straight into ffmpeg
(nothing is kept on disk besides check frames). Run with the repo .venv python."""
import csv, json, os, subprocess, shutil, sys
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = "<repo>"
SUM = f"{ROOT}/stress/results/summary"
OUT = f"{ROOT}/reports/corpus-stress-demo.mp4"
VID = f"{ROOT}/reports/video"
TMP = "<scratch>"
FPS, W, H = 30, 1920, 1080
BG, FG, MUTE, ACC = "#0d1117", "#e6edf3", "#8b949e", "#3fc1ff"
REPORT = f"{ROOT}/reports/stress-test.md"
rep = open(REPORT).read().split("\n")

# ---------------- numbers registry ----------------
NUMS = []
def src_line(snip):
    for i, l in enumerate(rep, 1):
        if snip in l:
            return i
    raise SystemExit(f"snippet not in report: {snip}")
def N(text, file, ref, snip=None):
    if snip:
        ref = f"line {src_line(snip)} ({ref})" if ref else f"line {src_line(snip)}"
    NUMS.append({"on_screen": text, "source_file": file, "source": ref})
R = "reports/stress-test.md"
HL = "stress/results/summary/headline.json"
BT = "stress/results/summary/b_timeseries.csv"

# ---------------- data ----------------
rows = list(csv.DictReader(open(f"{SUM}/b_timeseries.csv")))
def ffill(key):
    out, last = [], 0.0
    for r in rows:
        if r[key] != "":
            last = float(r[key])
        out.append(last)
    return np.array(out)
T = np.array([float(r["t_s"]) for r in rows])
USERS, ACKS = ffill("users"), ffill("acks_per_s")
PODS, SHARDS, ERR = ffill("api_pods"), ffill("shards"), ffill("errors_per_s")
assert ERR.sum() == 0
split_t = {}
for i in range(1, len(T)):
    if SHARDS[i] > SHARDS[i-1] and SHARDS[i] not in split_t:
        split_t[int(SHARDS[i])] = (T[i], int(SHARDS[i-1]))
hl = json.load(open(f"{SUM}/headline.json"))
MOVES = hl["B_final"]["bucket_moves"]["value"]
assert MOVES == 3584 and sorted(split_t) == [2, 3, 4]

# ---------------- card rendering ----------------
def new_fig():
    fig = plt.figure(figsize=(W/100, H/100), dpi=100, facecolor=BG)
    return fig
def to_rgb(fig):
    fig.canvas.draw()
    a = np.asarray(fig.canvas.buffer_rgba())[:, :, :3].copy()
    plt.close(fig)
    return a
def tx(fig, x, y, s, size=40, color=FG, weight="normal", ha="center", va="center", **kw):
    return fig.text(x, y, s, fontsize=size, color=color, fontweight=weight, ha=ha, va=va, **kw)
def tag(fig, s):
    tx(fig, 0.05, 0.92, s, 26, ACC, "bold", ha="left")
def foot(fig, s="measured on one laptop"):
    tx(fig, 0.5, 0.05, s, 24, MUTE)

def card_title():
    f = new_fig()
    tx(f, .5, .56, "Corpus: stress-tested backend", 66, FG, "bold")
    f.add_artist(plt.Line2D([.4, .6], [.45, .45], color=ACC, lw=5, transform=f.transFigure))
    tx(f, .5, .37, "measured on one laptop", 44, ACC)
    return to_rgb(f)

def card_A():
    f = new_fig(); tag(f, "A  ·  CAPACITY OF ONE SHARD")
    tx(f, .5, .66, "310–323", 150, ACC, "bold")
    tx(f, .5, .50, "acknowledged actions / s per shard", 44)
    tx(f, .5, .43, "at p99 < 300 ms", 44)
    tx(f, .5, .27, "≈ 9,600 labelers working at once per shard", 50, FG, "bold")
    foot(f, "1 shard · 6 API pods · 1 Postgres · measured on one laptop")
    N("310–323", R, "A row", "310–323 acknowledged")
    N("p99 < 300 ms", R, "A row", "310–323 acknowledged")
    N("≈ 9,600", R, "A → labelers row", "≈ 9,600 labelers")
    N("1 shard / 6 API pods / 1 Postgres", R, "A row", "6 API pods, 1 Postgres")
    return to_rgb(f)

def card_D():
    f = new_fig(); tag(f, "D  ·  RACES")
    tx(f, .5, .70, "1,200 rounds × 1,000 workers", 76, FG, "bold")
    tx(f, .5, .59, "grabbing the same task", 46, MUTE)
    tx(f, .5, .40, "exactly 1 winner", 110, ACC, "bold")
    tx(f, .5, .27, "every round", 50)
    foot(f, "1.2M claims · 9/9 race tests pass · measured on one laptop")
    N("1,200 rounds × 1,000 workers", R, "D row", "1,200 rounds × 1,000")
    N("exactly 1 winner", R, "D row", "1,200 rounds × 1,000")
    N("1.2M claims", R, "D row", "1.2M claims")
    N("9/9 race tests", R, "D row", "9/9 race tests")
    return to_rgb(f)

def card_E():
    f = new_fig(); tag(f, "E  ·  CHAOS UNDER LOAD")
    tx(f, .5, .70, "13 faults + 104 mover kills", 72, FG, "bold")
    tx(f, .5, .55, "240,626 acks", 80, FG)
    tx(f, .5, .35, "0", 150, ACC, "bold")
    tx(f, .5, .22, "acknowledged writes lost", 52)
    foot(f)
    N("13 faults", R, "E row", "13 faults injected")
    N("104 mover kills", R, "E row", "13 faults injected")
    N("240,626 acks", R, "E row", "240,626 acks")
    N("0 acknowledged writes lost", R, "E row", "0 acknowledged writes were lost")
    return to_rgb(f)

def card_F():
    f = new_fig(); tag(f, "F  ·  DOUBLE LABELING")
    tx(f, .27, .60, "9.955%", 120, ACC, "bold")
    tx(f, .27, .44, "double-labeled", 46)
    tx(f, .27, .36, "(target 10%)", 40, MUTE)
    tx(f, .73, .60, "100%", 120, ACC, "bold")
    tx(f, .73, .44, "of 1,587 disagreements", 46)
    tx(f, .73, .36, "sent to admin review", 46)
    foot(f)
    N("9.955%", R, "F row", "9.955% of labels")
    N("(target 10%)", R, "F row", "9.955% of labels")
    N("100%", R, "F row", "1,587 of 1,587")
    N("1,587", R, "F row", "1,587 of 1,587")
    return to_rgb(f)

def card_G():
    f = new_fig(); tag(f, "G  ·  INGEST")
    tx(f, .5, .62, "40.8", 170, ACC, "bold")
    tx(f, .5, .43, "files / s per ingest worker", 56)
    tx(f, .5, .31, "LocalStack + ffmpeg thumbnails", 36, MUTE)
    foot(f)
    N("40.8 files/s per ingest worker", R, "G row", "40.8 files/s for 1 worker")
    return to_rgb(f)

def card_C():
    f = new_fig(); tag(f, "C  ·  PETABYTE-SCALE METADATA")
    tx(f, .5, .76, "Metadata at ~petabyte size", 62, FG, "bold")
    tx(f, .5, .64, "17.8M assets / 53.4M tasks", 66, ACC, "bold")
    tx(f, .5, .50, "Claim query 1.9 ms", 66, FG, "bold")
    f.add_artist(plt.Line2D([.2, .8], [.40, .40], color=MUTE, lw=1.5, transform=f.transFigure))
    tx(f, .5, .31, "Throughput run confounded by background load", 38, MUTE)
    tx(f, .5, .25, "and a cold cache; rerun pending.", 38, MUTE)
    foot(f, "measured on one laptop · throughput is not quoted as a capacity number")
    N("~petabyte", R, "C row", "Metadata at about petabyte")
    N("17.8M assets", R, "C row / C table", "17.8M assets, 53.4M tasks")
    N("53.4M tasks", R, "C row / C table", "17.8M assets, 53.4M tasks")
    N("1.9 ms", R, "C row", "claim query itself takes")
    return to_rgb(f)

def card_proj():
    f = new_fig()
    tx(f, .5, .91, "Measured on a laptop vs projected to AWS", 52, FG, "bold")
    cx = [.05, .29, .48, .72]  # left edges
    hy = .78
    tx(f, cx[0], hy, "QUANTITY", 22, MUTE, "bold", ha="left")
    tx(f, cx[1], hy, "MEASURED (laptop)", 22, MUTE, "bold", ha="left")
    tx(f, cx[2], hy, "PROJECTED (AWS)", 22, ACC, "bold", ha="left")
    tx(f, cx[3], hy, "ASSUMPTION", 22, MUTE, "bold", ha="left")
    data = [
        ("Labelers per\nAurora shard", "≈ 9,600 per shard", "≥ 9,600\nworking at once", "Laptop A result; Aurora has\nmore cores and RAM than\nthe 8 Docker cores here"),
        ("Shards for 50k\nlabelers at once", "—", "≈ 6 shards", "9,600 each; the rebalancer\nadds them on its own"),
        ("Ingest for 10 TB/day\nof 2 MB images", "40.8 files/s\nper worker", "≈ 2 workers,\nrun 3 for headroom", "5M files/day ≈ 58 files/s;\nKEDA scales them"),
        ("Media storage\nat 1 PB", "—", "S3 + CloudFront", "Never stored in Postgres"),
    ]
    y0, dy = .66, .165
    for i, (q, m, p, a) in enumerate(data):
        y = y0 - i*dy
        f.add_artist(plt.Line2D([.05, .95], [y+.075, y+.075], color="#30363d", lw=1.2, transform=f.transFigure))
        tx(f, cx[0], y, q, 25, FG, "bold", ha="left")
        tx(f, cx[1], y, m, 25, MUTE, ha="left")
        tx(f, cx[2], y, p, 27, ACC, "bold", ha="left")
        tx(f, cx[3], y, a, 21, MUTE, ha="left")
    tx(f, .5, .05, "Projected figures are estimates, not measurements.", 26, ACC)
    N("≈ 9,600 per shard (measured)", R, "A → labelers row", "≈ 9,600 labelers")
    N("≥ 9,600 (projected)", R, "projections table", "≥ 9,600 working at once")
    N("50k labelers", R, "projections table", "Shards for 50k")
    N("≈ 6 shards (projected)", R, "projections table", "≈ 6 shards")
    N("10 TB/day of 2 MB images", R, "projections table", "10 TB/day of 2 MB")
    N("≈ 2 workers, run 3 (projected)", R, "projections table", "≈ 2 workers, run 3")
    N("5M files/day ≈ 58 files/s", R, "projections table", "5M files/day")
    N("40.8 files/s per worker (measured)", R, "G row", "40.8 files/s for 1 worker")
    N("1 PB", R, "projections table", "Media storage at 1 PB")
    N("9,600 each; 8 Docker cores", R, "projections table assumptions", "Laptop A result")
    return to_rgb(f)

def card_close():
    f = new_fig()
    tx(f, .5, .88, "Corpus: stress-tested backend", 56, FG, "bold")
    items = [
        ("310–323 acks/s per shard", "at p99 < 300 ms, ≈ 9,600 labelers at once"),
        ("1 winner, every round", "1,200 rounds × 1,000 workers"),
        ("0 acknowledged writes lost", "13 faults + 104 mover kills, 240,626 acks"),
        ("Self-scaled with no manual step", f"{MOVES:,} bucket moves, 0 errors"),
        ("9.955% double-labeled", "100% of 1,587 disagreements to admin review"),
        ("40.8 files/s per ingest worker", "C rerun on a quiet machine pending"),
    ]
    for i, (a, b) in enumerate(items):
        y = .74 - i*.105
        tx(f, .08, y+.012, a, 33, ACC, "bold", ha="left")
        tx(f, .08, y-.03, b, 24, MUTE, ha="left")
    tx(f, .5, .06, "Measured on one M1 Max laptop unless marked projected.", 26, FG)
    N("Closing summary figures", R, "same sources as scenes A, D, E, B, F, G, C above")
    N("3,584 bucket moves", HL, "B_final.bucket_moves.value")
    N("0 errors (B)", HL, "B_final.total_errors.value")
    N("M1 Max laptop", R, "header", "M1 Max")
    return to_rgb(f)

# ---------------- B chart ----------------
class Chart:
    def __init__(self):
        self.f = new_fig()
        f = self.f
        tx(f, .05, .94, "B  ·  SELF-SCALING UNDER LOAD", 26, ACC, "bold", ha="left")
        self_hdr = tx(f, .95, .94, "", 24, MUTE, ha="right")
        self.axs = {}
        def mk(name, y, h):
            ax = f.add_axes([.06, y, .66, h], facecolor="#11161d")
            ax.set_xlim(0, T[-1]); ax.set_xticks([]); ax.set_yticks([])
            for s in ax.spines.values(): s.set_color("#30363d")
            self.axs[name] = ax; return ax
        a1 = mk("load", .55, .32); a2 = mk("scale", .27, .22); a3 = mk("err", .13, .09)
        a1.set_ylim(0, ACKS.max()*1.1)
        a1b = a1.twinx(); a1b.set_ylim(0, USERS.max()*1.1); a1b.set_yticks([])
        for s in a1b.spines.values(): s.set_visible(False)
        a2.set_ylim(0, PODS.max()+1.6)
        a3.set_ylim(-1, 4)
        a1.text(.01, .92, "acks / s", color=ACC, fontsize=20, transform=a1.transAxes, va="top", fontweight="bold")
        a1.text(.01, .80, "load (users)", color=FG, fontsize=20, transform=a1.transAxes, va="top")
        a2.text(.01, .93, "API pods", color=ACC, fontsize=20, transform=a2.transAxes, va="top", fontweight="bold")
        a2.text(.01, .73, "shards", color=FG, fontsize=20, transform=a2.transAxes, va="top")
        a3.text(.01, .90, "errors / s", color=FG, fontsize=20, transform=a3.transAxes, va="top")
        self.l_acks, = a1.plot([], [], color=ACC, lw=2.5)
        self.l_users, = a1b.plot([], [], color=FG, lw=2, ls="--", alpha=.9, drawstyle="steps-post")
        self.l_pods, = a2.plot([], [], color=ACC, lw=3.5, drawstyle="steps-post")
        self.l_sh, = a2.plot([], [], color=FG, lw=3.5, drawstyle="steps-post")
        self.l_err, = a3.plot([], [], color=FG, lw=3)
        self.cursor = [ax.axvline(0, color=MUTE, lw=1) for ax in (a1, a2, a3)]
        self.ann = []  # (t, artists)
        for n, (t, prev) in split_t.items():
            arts = [ax.axvline(t, color=ACC, lw=1.5, ls=":", visible=False) for ax in (a1, a2, a3)]
            lab = a3.text(t+5, 3.4, f"split {prev} → {n}", color=ACC, fontsize=15,
                          fontweight="bold", va="top", visible=False)
            self.ann.append((t, arts+[lab]))
        # readouts
        self.ro = {}
        specs = [("users", "users", .80), ("acks", "acks / s", .64), ("pods", "API pods", .48),
                 ("shards", "shards", .32), ("errs", "errors", .16)]
        for k, lab, y in specs:
            tx(f, .86, y+.075, lab, 22, MUTE)
            self.ro[k] = tx(f, .86, y, "", 60, ACC if k in ("acks", "errs") else FG, "bold")
        self.clock = self_hdr
        self.cap = tx(f, .5, .045, "", 50, ACC, "bold")
        self.cap.set_alpha(0)
        N("elapsed t_s readout", BT, "column t_s (0..1566)")
        N("users readout (0 to 60)", BT, "column users")
        N("acks / s readout (max 264)", BT, "column acks_per_s")
        N("API pods readout (1 to 8, then 2)", BT, "column api_pods")
        N("shards readout (1 to 4)", BT, "column shards (blank cells forward-filled)")
        N("errors readout (always 0)", BT, "column errors_per_s, cumulative sum = 0")
        for n, (t, prev) in split_t.items():
            N(f"shard split {prev} → {n} at t={int(t)} s", BT, f"first row where column shards becomes {n}")
        N("3,584 bucket moves", HL, "B_final.bucket_moves.value")
        N("0 errors", HL, "B_final.total_errors.value")
    def frame(self, k, nframes, cap_alpha):
        idx = int(round(k/(nframes-1)*(len(T)-1)))
        s = slice(0, idx+1)
        self.l_acks.set_data(T[s], ACKS[s]); self.l_users.set_data(T[s], USERS[s])
        self.l_pods.set_data(T[s], PODS[s]); self.l_sh.set_data(T[s], SHARDS[s])
        self.l_err.set_data(T[s], np.zeros(idx+1))
        for c in self.cursor: c.set_xdata([T[idx], T[idx]])
        for t, arts in self.ann:
            for a in arts: a.set_visible(T[idx] >= t)
        self.ro["users"].set_text(f"{int(USERS[idx])}")
        self.ro["acks"].set_text(f"{int(ACKS[idx])}")
        self.ro["pods"].set_text(f"{int(PODS[idx])}")
        self.ro["shards"].set_text(f"{int(SHARDS[idx])}")
        self.ro["errs"].set_text("0")
        self.clock.set_text(f"per-second data, sped up  ·  t = {int(T[idx])} s")
        self.cap.set_text(f"{MOVES:,} bucket moves · 0 errors"); self.cap.set_alpha(cap_alpha)
        self.f.canvas.draw()
        return np.asarray(self.f.canvas.buffer_rgba())[:, :, :3]

# ---------------- encode ----------------
def main():
    os.makedirs(TMP, exist_ok=True)
    os.makedirs(f"{VID}/check", exist_ok=True)
    scenes = [("title", card_title(), 5), ("A", card_A(), 6), ("D", card_D(), 5), ("E", card_E(), 5),
              ("F", card_F(), 5), ("G", card_G(), 4)]
    tail = [("C", card_C(), 9), ("proj", card_proj(), 11), ("close", card_close(), 8)]
    bg = np.array([13, 17, 23], dtype=np.float32)
    FADE = 10
    ff = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                           "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "medium",
                           "-crf", "18", "-pix_fmt", "yuv420p", "-r", str(FPS), "-movflags", "+faststart", OUT],
                          stdin=subprocess.PIPE)
    saved = {}
    def put(a):
        ff.stdin.write(np.ascontiguousarray(a).tobytes())
    def fade(img, n, k):
        al = min(1, k/FADE, (n-1-k)/FADE) if n > 1 else 1
        return (bg + (img.astype(np.float32)-bg)*max(al, 0)).astype(np.uint8)
    def run_static(name, img, secs):
        n = int(secs*FPS)
        for k in range(n):
            put(fade(img, n, k))
            if k == n//2: saved[name] = img
    for name, img, secs in scenes: run_static(name, img, secs)
    ch = Chart(); n = 26*FPS
    for k in range(n):
        capa = 0.0 if k < n-4*FPS else min(1, (k-(n-4*FPS))/FPS)
        fr = ch.frame(k, n-3*FPS, capa) if k < n-3*FPS else ch.frame(n-3*FPS-1, n-3*FPS, capa)
        put(fade(fr, n, k))
        if k == 12*FPS: saved["B_mid"] = fr.copy()
        if k == n-FPS: saved["B_end"] = fr.copy()
    for name, img, secs in tail: run_static(name, img, secs)
    ff.stdin.close(); ff.wait()
    from PIL import Image
    for name, img in saved.items():
        Image.fromarray(img).save(f"{VID}/check/{name}.png")
    json.dump({"note": "Every number rendered in the video. Values are copied verbatim from the listed source; no number is computed. Chart axes carry no tick numbers.",
               "entries": NUMS}, open(f"{VID}/numbers.json", "w"), indent=2, ensure_ascii=False)
    shutil.rmtree(TMP, ignore_errors=True)
main()
