# Coexistence rules (HARD RULES — the machine is shared with other agents)

Other agents run on this Mac at the same time as us. Observed on 2026-11-30:
- Another Claude Code session runs a Homebrew Postgres 16 on **127.0.0.1:55432** (data dir under
  <scratch>). **Never connect to it, stop it, or use port 55432.**
- Long-running Python jobs in `<another project>` (conda env
  `pidnn`): `stage_a.py`, `run_cell_g11.py`, `pb_super.py`, `pb_polish_daemon.py`, etc.
- `~/corpus` is a DIFFERENT project (synthetic ranch imagery). Never write there.
- Codex / OpenCode / VS Code processes.

## Rules for every agent and script in this repo
1. **Work only inside `<repo>`** (plus your own git worktree and
   the system temp dir). Never touch `~/corpus`, `~/Simulation`, or other agents' temp dirs.
2. **Never kill by name.** No `pkill python`, `killall postgres`, `kill $(pgrep ...)`. Kill only
   PIDs you started and recorded, or containers carrying our label.
3. **Docker isolation.** Compose project name is `corpusplat`; every container/volume/network
   name starts with `cpx-` and carries label `com.corpusplat=1`. Cleanup uses ONLY
   `docker compose -p corpusplat down -v` or `docker ... --filter label=com.corpusplat=1`.
   **Never** run `docker system prune`, `docker volume prune` or `docker rm -f $(docker ps -aq)`
   without that label filter.
4. **Ports: only the 16xxx range below.** Bind to 127.0.0.1 only.

   | Service | Host port |
   |---|---|
   | shard-0 .. shard-7 Postgres | 16540 .. 16547 |
   | identity Postgres | 16530 |
   | test-only Postgres (RAM, tmpfs) | 16531 |
   | Redis | 16379 |
   | Redpanda Kafka API / admin | 16092 / 16644 |
   | LocalStack (S3, SQS, DynamoDB) | 16566 |
   | OpenSearch | 16920 |
   | Toxiproxy API / proxied shards | 16474 / 16640–16643, 16648 (shard-4), 16645–16647 |
   | Redpanda pod-facing listener (k3d) | 16093 |
   | API (host-run uvicorn) | 16800 .. 16819 |
   | k3d API server / ingress | 16443 / 16880 |
   | Locust web / metrics | 16089 / 16090 |
   | Local mode (`make local`, project `corpuslocal`): labeler / admin websites | 16830 / 16831 |
   | Local mode: LocalStack (presigned media URLs for the browser) / API | 16832 / 16833 |

   Local mode publishes nothing else: its databases, Redis and Redpanda are reachable only inside the
   `corpuslocal` Docker network, so it cannot clash with the test stack's ports.

   Before binding, check the port is free (`lsof -nP -iTCP:<port> -sTCP:LISTEN`); if it is not,
   STOP and report — do not pick another range on your own.
5. **CPU/RAM.** Docker is capped at 32 GB / 10 CPUs. Load generators run under `nice -n 5`.
   The stress recorder logs machine-wide load average and the top non-corpus processes each
   second so the report can state background load honestly.
6. **Disk.** See `ssd-budget.md`. The disk guard counts device-wide writes (it includes other
   agents' writes — that is conservative and fine).
