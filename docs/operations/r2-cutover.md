# R2 — Shadow traffic and cutover (cutover runbook)

> **Roadmap:** §7 R2. **Prerequisite:** the R1 gates in
> [r1-access-layer-validation.md](r1-access-layer-validation.md) §5 — read that
> table before starting. This runbook assumes the access layer is deployed and
> measured, not merely installed.
>
> **Audience:** the operator doing the cutover, and whoever gets paged if it
> goes wrong.

---

## 0. Read this first: pgpool is gone, so the old rollback no longer exists

The roadmap was written when pgpool-II was still serving clients, and R2's
one-line plan said *"rollback = repoint"*. **Roadmap R3 removed pgpool from the
repository**, which deletes the thing that rollback used to point at.

| | Before R3 | **Now** |
|---|---|---|
| Client endpoint | pgpool VIP `:9999` | HAProxy VIP `:5000/:5001/:5002` |
| Rollback target | repoint to pgpool's VIP | **there is no pgpool to repoint to** |
| Downtime class of a rollback | seconds (repoint) | minutes (see below) |

This is not a reason to skip the cutover — operating a stack you have measured
and validated beats operating one you have not. But the rollback must be chosen
**before** the cutover starts, not improvised during it.

### Pick the rollback before you start

| Option | What it costs | When to choose |
|---|---|---|
| **A. Point the app at a DB node's `:5432`** | Loses pooling; every app connection becomes a server connection, so a connection-heavy app can exhaust `max_connections`. Read routing is manual. | Default for a single small app. Keep the connection count low and watch `pg_stat_activity`. |
| **B. Keep HAProxy, change nothing but the app's host** | None — this is not a rollback, it is a retry. | The failure is in the app's connection handling, not in the access layer. |
| **C. Redeploy pgpool from the pre-R3 commit** | ~15 min deploy plus re-validation; the branch history keeps the playbook (`git log --diff-filter=D -- playbooks/04_Configure_Pgpool.yml`) | Only if you discover a pooler-wide defect that makes the whole track unusable. |

**Do not** treat option C as a plan: it resurrects a stack whose removal is
enforced by `tests/r3_decommission_selftest.yml`, so the test suite will fail
until the removal is re-applied. That is deliberate friction — a rollback that
quietly becomes the new steady state is worse than an outage.

---

## 1. Preconditions (all must be true)

| Check | Command | Requirement |
|---|---|---|
| R1 gates closed or knowingly waived | see §5 of the R1 runbook | no cell says "UNANSWERED" for a gate that matters to this app |
| Access layer healthy on every node | `bash /usr/local/sbin/cluster_health.sh` | `RESULT OK`, `access_ports=5/5` |
| VIP owned by one node only | `ip -4 addr` on each node | exactly one holds the VIP |
| Baseline captured | `tests/scripts/read_distribution.sh` | reads are non-zero on all backends |
| Rollback chosen | this document §0 | written down, with the person who owns the decision |

---

## 2. Shadow the traffic

Goal: observe the access layer under *real* traffic without moving clients.

1. Mirror at the load balancer or the app's connection string (whichever is
   cheaper for you) to the **access-layer VIP**, while production still uses
   the old path — if one still exists for that app.
2. Run for at least one full traffic cycle, including the busiest hour.
3. Compare, per app:

| Metric | Where | Accept when |
|---|---|---|
| Error rate | app logs | equal to the old path, not "close enough" |
| p99 latency | app metrics | within the R0 budget for that app |
| Connections held | `SHOW POOLS` on a pooler | `sv_active` well under `default_pool_size` |
| Server connections | `SELECT count(*) FROM pg_stat_activity` | below `max_connections` with headroom |
| Stale reads | app-specific | within that data class's contract (roadmap §5) |

**Stop condition:** any metric worse than the old path, unexplained, is a stop.
Do not proceed to §3 to "see if it settles".

For a single-node lab there is nothing to shadow against — in that case prove
it differently: drive the app's own test suite through the VIP
(`PGHOST=<vip> PGPORT=5000`) and record the result before touching anything.

---

## 3. Cut over one app

1. Announce the window. A cutover is a change to where clients connect, so it
   is a change clients see.
2. Repoint **one non-critical app**: writes to `:5000`, reads to `:5001`,
   session-pinned work to `:5002`. Do not point an app at a single port "to
   simplify" — the port *is* the routing contract (roadmap §3.1).
3. Watch, for at least the shadow period:

```bash
# on a DB node, with credentials exported
bash /usr/local/sbin/cluster_health.sh                  # RESULT OK
psql -h <vip> -p 5000 -U <app> -d <db> -c 'SELECT 1;'   # write path
psql -h <vip> -p 5001 -U <app> -d <db> -c 'SELECT 1;'   # read path
```

4. Verify the app's behaviour, not just connectivity: logins, transactions,
   and anything with session state (temporary tables, `SET`, advisory locks
   on a single connection).
5. Only after that app is clean for its full cycle, move the next one.

### Client-side requirements to state explicitly

HAProxy's health checks take `inter × fall` to notice a role change — with the
shipped `inter 1s fall 2` that is ~2 s, and Patroni's own failover sits on top.
**An app must survive a multi-second write outage:** connect timeout, statement
timeout, and retry with idempotency. An app without that has not been validated
by any amount of server-side testing.

---

## 4. Rollback, if you need it

Execute the option chosen in §0. It is not "repoint" any more:

```bash
# Option A: bypass the access layer for this app
#   change the app's host to a DB node IP and its port to 5432, then
#   watch that you are not exhausting max_connections:
psql -h <node> -p 5432 -U <app> -d <db> -c \
  "SELECT count(*), state FROM pg_stat_activity GROUP BY state;"
```

Record what failed and why **before** the retry. A rollback without a written
cause turns the next cutover attempt into a guess.

---

## 5. What closes R2

| Evidence | Where it goes |
|---|---|
| Shadow comparison per app | `tests/results/<date>-r2/` |
| Cutover timeline per app | same |
| Any rollback, with cause | same, plus an entry in the roadmap §7 |
| Post-cutover gate re-run | the R1 runbook §5 table, refreshed |

Once every app is on the access layer and the table still reads PASS, R2 is
done and R4 (keep-up cadence) is the only phase left.
