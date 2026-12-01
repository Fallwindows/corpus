"""Sample pg_stat_activity wait events on a shard (diagnosis). python -m stress.attacks.waitsample DSN SECONDS"""
import asyncio, sys, time, collections, json
import asyncpg
async def main(dsn, secs):
    c = await asyncpg.connect(dsn)
    h = collections.Counter(); st = collections.Counter(); n = 0
    end = time.time() + secs
    while time.time() < end:
        for r in await c.fetch("SELECT state, coalesce(wait_event_type,'CPU') wt, coalesce(wait_event,'-') we FROM pg_stat_activity "
                               "WHERE backend_type='client backend' AND pid<>pg_backend_pid()"):
            st[r['state']] += 1
            if r['state'] == 'active':
                h[f"{r['wt']}:{r['we']}"] += 1
        n += 1
        await asyncio.sleep(0.2)
    cp = await c.fetchrow("SELECT * FROM pg_stat_bgwriter")
    print(json.dumps({"samples": n, "states_avg": {k: round(v/n,1) for k,v in st.items()},
                      "active_wait_avg": {k: round(v/n,2) for k,v in h.most_common(15)},
                      "bgwriter": {k: str(v) for k,v in dict(cp).items()}}, indent=1))
asyncio.run(main(sys.argv[1], float(sys.argv[2])))
