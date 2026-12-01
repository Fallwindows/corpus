"""Client-visible recovery per fault: python -m stress.attacks.recovery <E run dir>
Recovery = first second >= fault end where acks/s >= 50% of the 20 s pre-fault mean for 5 consecutive s and err_s==0,
measured from injection. Also counts errors and zero-ack seconds within [inject, recovery]."""
import json, sys
import pandas as pd
rd = sys.argv[1]
df = pd.read_csv(f"{rd}/timeseries.csv").set_index("ts")
out = []
for l in open(f"{rd}/chaos_events.jsonl"):
    f = json.loads(l)
    t = int(f["injected_at"]); end = int(f["recovered_at"] or t)
    pre = df.loc[t - 20:t - 1].acks_s.mean()
    rec = None
    for s in range(max(t, end if f["fault"].startswith(("kill", "stop", "pause", "redpanda")) else t), t + 400):
        w = df.loc[s:s + 4]
        if len(w) == 5 and (w.acks_s >= 0.5 * pre).all() and (w.err_s == 0).all():
            rec = s - t; break
    win = df.loc[t:t + (rec or 0)]
    out.append({"fault": f["fault"], "target": f["target"], "ok": f["ok"], "infra_recovery_s": f["recovery_s"],
                "client_recovery_s": rec, "errors": int(win.err_s.sum()), "zero_ack_s": int((win.acks_s == 0).sum()),
                "pre_acks_s": round(pre, 1)})
for o in out: print(o)
json.dump(out, open(f"{rd}/recovery.json", "w"), indent=1)
