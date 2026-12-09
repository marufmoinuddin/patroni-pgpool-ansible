# Architecture Roadmap — the next generation of this cluster

**Date:** 2026-12-09 (rev. 3) · **Status: hypothesis, gated by evidence — not a decision yet**
**Supersedes:** the access-layer half of [telco-grade-improvement-plan.md](telco-grade-improvement-plan.md) §5 (Phase 3 decision)
**Rev. 3 incorporates:** two external reviews (rev. 1 and rev. 2) plus re-verification of every
load-bearing claim against primary sources (§9).

> **Framing:** the **default track is HAProxy + PgBouncer** — the boring, proven,
> fully-sized pattern the audit, the telco plan §5 and the independent pooler
> review all converge on. **PgDog is a gated candidate** with entry conditions,
> not vetoes. **Durability is stated as a conditional**, never as an unconditional
> "RPO 0" (see §3 — Patroni's own docs forbid that claim).

---

## 1. The hard constraints and what satisfies them

1. **Strictly 3 nodes** — no extra machines today.
2. **HA + failover** — Patroni remains the *only* promotion authority.
3. **Reads served by all 3 nodes** (primary included) — *with the staleness
   consequence stated honestly: see §4.*

| Requirement | HAProxy + PgBouncer (default) | PgDog (candidate) | pgpool-II (today) |
|---|---|---|---|
| 3-node co-located | ✓ | ✓ | ✓ |
| Single failover authority | ✓ REST checks follow Patroni | ✓ health checks follow Patroni | ✗ watchdog = second quorum system |
| Reads from all 3 nodes | ✓ Patroni `GET /read-only` (verified: includes the primary) | ✓ primary in read pool by default | ✓ (its one genuine strength) |
| Connection multiplexing | ✓ PgBouncer transaction mode | ✓ transaction mode | ✗ one forked child per client session |
| Read/write split | by port — two endpoints | transparent, SQL-aware | transparent, misclassification risk |
| Platform | any Linux | prebuilts need **glibc 2.39+** (Debian 13 / Ubuntu 24.04+ / RHEL 10); source builds, Docker and Helm exist — a **packaging constraint with a supply-chain cost**, not an absolute veto | any Linux |
| Licence | MIT / BSD-style | **AGPL-3.0** — the licence itself permits internal use without sharing source; the gate is **corporate policy**, so the legal verdict comes first | permissive |
| Maturity | ~decade of production use | **beta** (autobase's README: "currently in beta testing, default in Autobase 3.0"; maintainers await a first production-ready release) | very high |

**Standing correction:** pgpool's connection cap is raisable (`num_init_children`,
at memory cost). The real gap is the absence of transaction-level multiplexing.

---

## 2. Target architecture — default track (strictly 3 nodes)

```
                        apps (one VIP, three ports)
                                  │
                     VIP 192.168.122.200 (keepalived, tracks the
                     local HAProxy health; two-VIP/ECMP option in §5)
                                  │
        ┌─────────────────────────┼─────────────────────────┐
        │ db1 (primary)           │ db2 (sync standby)      │ db3 (replica)
        │ HAProxy :5000 write     │  (identical stack on every node)
        │         :5001 read-all  │
        │         :5002 session    │
        │ PgBouncer xN :6432      │  (peered so_reuseport fleet, §2.3)
        │            :6433 sess   │
        │ PostgreSQL 16 + Patroni ◄┼── streaming + slots ──►
        │ etcd (own NVMe, CPU res)│
        └─────────────────────────┴─────────────────────────┘
              pgBackRest repo host + S3 repo2 · Prometheus on every layer
```

### 2.1 Port contract

| Port | Purpose | Health check |
|------|---------|--------------|
| 5000 | **writes** — primary only | Patroni `GET /primary` |
| 5001 | **reads — all 3 nodes** | Patroni `GET /read-only` (includes the primary) |
| 5002 | session-mode pool + direct 5432 (replication, session-state apps, backups) | `GET /primary` |
| 6432 / 6433 | PgBouncer transaction / session pools (local, peered fleet) | local check service |

### 2.2 Failover budget — stated as arithmetic, not magic

`on-marked-down shutdown-sessions` cuts a demoted node's sessions **after HAProxy
detects the role change**, which takes `inter × fall` — with the telco plan §5
defaults (`inter 1s fall 2`) about 2 s; with looser checks (e.g. `inter 3s
fall 3`) up to ~9 s. The client-visible write gap is therefore:

```
Patroni detection + promotion (ttl 20 / loop_wait 5 → ~15–25 s)
+ HAProxy detection (inter × fall)
+ client reconnect + retry
```

Tune `inter`/`fall` against REST-API load, and **measure the whole budget in
R1** — never assume it. The real contract with clients is behaviour, not
infrastructure: **retry with backoff, idempotent writes, driver connect/read
timeouts** (libpq `target_session_attrs`, JDBC `targetServerType`) are a hard
application requirement, documented in the runbook and tested by the canary
writer.

### 2.3 The PgBouncer fleet — peered, and budgeted per instance

- PgBouncer is single-threaded; the sizing algorithm already computes the
  instance count (`sz_pgb_instances`, `so_reuseport`). With multiple processes,
  **a cancel request can land on a process that doesn't own the query** — the
  fix is PgBouncer **peering** (`[peers]` section + unique `peer_id` per
  instance), which forwards cancels to the right owner. Non-negotiable for the
  fleet.
- **Every budget is per instance:** `max_client_conn`, `default_pool_size` and
  `reserve_pool_size` apply to each process, so the sizing asserts multiply by
  the instance count (the existing guard rails already do; keep it that way).
- **Prepared statements:** PgBouncer ≥ 1.21 tracks protocol-level named
  prepared statements in transaction mode (`max_prepared_statements`). Test
  every driver/ORM against the pinned version in R1; SQL-level `PREPARE`/`EXECUTE`
  text is still not rewritten.
- Session-state apps (SET, advisory locks, LISTEN, temp tables) use the
  session-mode pool on 5002/6433 — the two-pool pattern from the telco plan §5.

---

## 3. Durability — the honest statement, and the quorum-commit option

**What we will NOT claim:** unconditional "RPO 0". Patroni's own docs: *"Turning
on synchronous_mode does not guarantee multi node durability of commits under
all circumstances. When no suitable standby is available, primary server will
still accept writes, but does not guarantee their replication."*

**What we will claim, after configuration and testing:** *"zero acknowledged-commit
loss under any single failure, with strict or quorum commit configured."*

The configuration choice for a 3-node cluster, evaluated in R1:

| Mode | Behaviour | Trade-off |
|---|---|---|
| `synchronous_mode: true` (today) | FIRST-1 sync standby; falls back to async if no sync standby | RPO window when the sync standby dies; writes never block |
| `+ synchronous_mode_strict` | blocks writes when no sync standby | write availability loss; Patroni docs still warn edge cases exist |
| **`synchronous_mode: quorum`** (evaluate) | `ANY N` of the sync standbys; verified property: *"any subset of voters that can achieve quorum includes at least one node with the latest successful commit"* | a slow standby is covered by the other (tail latency win); with strict, commits block only when no voters remain |

For 3 nodes, quorum commit means the primary + both standbys vote: either
standby acknowledging suffices, so **one standby failing does not block writes
and does not open an RPO window** — strictly better than FIRST-1 for this
topology. R1 measures commit latency under both modes and the canary writer
proves the durability claim under single-failure chaos.

**Interaction with reads:** with quorum commit, Patroni exposes
`GET /read-only-quorum` (verified) — primary + quorum nodes only. That bounds
staleness but serves reads from **2 nodes**, in tension with constraint 3.
Resolution: the per-class routing policy (§4), not a pooler feature.

---

## 4. Read routing — the staleness contract, per data class

- **5001 (`/read-only`) serves reads from all 3 nodes, including the async
  third — whose staleness is unbounded by default.** Two bounded options,
  both R1 test items: whether `/read-only` honours the `lag=` parameter the
  way `/replica` and `/async` document it (verify against the pinned Patroni
  version), or switch the listener to `/read-only-quorum` and accept 2-node
  reads for latency-sensitive classes.
- **Charging, balance and read-your-writes reads go to 5000** — per data
  class, from the Phase 0 requirements sheet. Same policy as under pgpool.
- **Reads on the primary compete with the telco write path.** Measure the
  p99 write impact of read traffic on 5001 in R1. If it bites, the HAProxy
  `backup` option (primary serves reads only when both replicas are down)
  exists — but it conflicts with constraint 3, so it is a measured decision,
  not a default.

---

## 5. etcd co-location, the VIP, and N+1 reality

### 5.1 etcd — a condition, with failsafe_mode stated precisely

`failsafe_mode` (on) lets the primary keep running during a DCS outage **only
if it can reach ALL known members via the REST API — if any member doesn't
respond, it is demoted** (verified, Patroni docs). It covers DCS-only faults
(etcd process crash, slow etcd disk on a busy host). It does **nothing** for
node loss or a partition involving another member. Therefore:

1. etcd gets its own NVMe volume (extend the storage guard to refuse shared
   disks) and a CPU reservation (systemd `CPUWeight=`, realtime I/O class).
2. **Measured:** etcd WAL fsync p99 < 10 ms under full database load — a
   standing health-monitor alert, re-checked in every chaos run.
3. Escape hatch, priced correctly: **three small VMs (2–4 vCPU, 8 GB)**, not a
   fourth big server. The `[etcd_nodes]` witness group is already supported.

### 5.2 N+1, not N+2 — the operational rule

With 3 nodes, **one node failing while another is in maintenance takes out
quorum for both etcd and Patroni at once.** The runbook makes it a hard rule:
never take a second node into maintenance while one is down; if the maintenance
window cannot wait, spin up the etcd witness VMs first. HA is not DR — the
cross-site standby cluster and the restore/promotion drills from the telco
plan §8 remain hard gates, unchanged by anything in this roadmap.

### 5.3 The VIP — decided by chaos testing

- **keepalived tracking HAProxy health (default):** a hung access layer *is*
  detected; VRRP floats an address only — it is not a failover authority.
- **vip-manager (alternative):** one consensus authority, but traffic funnels
  through the leader node's HAProxy (two idle), a hung HAProxy with healthy
  Postgres is invisible to it, and its behaviour when etcd is unreachable is
  **unverified — chaos scenario 5 records what happens to the VIP**.
- **Capacity note:** one VIP funnels all client traffic through one HAProxy
  node. HAProxy nodes are identical and stateless, so **two VIPs or ECMP are
  safe** and are an R1 measurement item for heavy read traffic.
- Multi-host connection strings remain the no-VIP option for modern apps.

---

## 6. Migration plan — phased, gated, sequential

> **R0 stop rule:** if measured peak connections fit comfortably inside the
> tuned pgpool ceiling and read scaling is adequate, the access layer is not
> your problem. Record the numbers, revisit quarterly.

### R0 — Baseline, requirements, track decision (1 week)

Canary writer, split-brain probe, fault-injection harness under real load.
Record TPS, p99, failover duration, write gap, **peak concurrent connections**,
read/write ratio. The track decision checklist:

| Question | Answer drives |
|---|---|
| Peak connections vs the tuned pgpool ceiling? | Whether to move at all |
| Apps that cannot take a second endpoint / multi-host string? | > 0 → PgDog candidate becomes *relevant* |
| Stale-read tolerance per data class (charging = none)? | The 5000/5001(/read-only-quorum) routing policy |
| **Legal verdict on AGPL-3.0** (corporate policy) | Before any PgDog lab hour |
| Platform: prebuilt glibc ≥ 2.39, or accept source-build supply-chain cost? | PgDog entry condition |
| Vendor support contract required? | PgDog enterprise vs Percona/EDB paths |

**Gate:** the Phase 0 RTO/RPO sheet signed off — these numbers become the R1
gates, never "better than pgpool".

### R1 — Build the default track beside pgpool, harden it, measure it (1–2 weeks)

Deploy HAProxy + PgBouncer (peered fleet) on new ports beside the running
pgpool. **TLS and the firewall allow-list are part of R1.** Chaos matrix
against this track **alone**. Beyond the rev. 2 gates (50 consecutive
failover runs within the RTO target, zero lost acknowledged commits, zero
split-brain samples, 24-hour soak at 1.5× peak, etcd fsync p99 < 10 ms,
reads observed on all 3 nodes, capacity = measured peak + headroom), R1 now
also measures:

1. **The full failover budget** (§2.2) — Patroni promotion + HAProxy
   detection + client retry, end to end, under load.
2. **Quorum commit vs FIRST-1** (§3): commit p99/p50 under both, canary
   durability under single-standby failure, and the strict-mode write-block
   behaviour.
3. **Read-side reality:** whether `/read-only` honours `lag=`; stale-read
   count on 5001 per class; **write-path p99 impact of primary reads**;
   one-VIP HAProxy saturation (and the two-VIP/ECMP comparison if it bites).
4. **Driver matrix:** prepared statements, cancel requests (peering), and
   session-state behaviour against the pinned PgBouncer version.

### R1b — PgDog candidate track (only if R0 relevance + entry conditions clear)

Same harness, same gates, run after the default track's numbers — plus the
PgDog-specific tests from rev. 2 (replica TCP-kill ban time, primary-crash
write-reroute timing, 10k write-then-read stale-read count, **measured read
distribution** — manual transactions route to the primary, so ORM-wrapped
workloads may land most reads there anyway; access-layer kill on the VIP
node; etcd quorum vs VIP; version pin + upgrade rehearsal). **Adopt only if
it beats the default track on the same gates.**

### R2 — Shadow and cutover (1 week)

Mirror traffic, compare latency/errors, move one non-critical app, then the
rest. Rollback = repoint.

### R3 — Decommission pgpool (1 day)

Delete the watchdog/scripts/reattach surface, drop the pgpool superusers.
The diff is the evidence.

### R4 — Keep-up cadence (ongoing)

- **Scheduled full-deploy CI** (autobase's pattern): boots a 3-node lab,
  runs `site.yml`, scripted failover with the canary writer.
- Quarterly landscape review — the watch list now includes:
  - **PgDog**: did it reach a production-ready release, shed the prebuilt
    platform floor, or change licence terms?
  - **Datadog PG Proxy** (verified: `DataDog/pg-proxy`, **Apache-2.0**, Go,
    transaction pooling, dynamic read routing opt-in per connection, 4T
    messages/month at Datadog): a serious new entrant; watch for API
    stability and production stories outside Datadog before considering it.
  - PgBouncer/Patroni/PostgreSQL minors.
- Quarterly restore + DR promotion drills (telco plan §8 gates).

---

## 7. Audience deliverables

| Audience | What wins them | Where it comes from |
|---|---|---|
| **DevOps** | Explicit port contract, peered pooler fleet, Prometheus everywhere, CI that deploys, one-command TLS | §2, R1, R4, `09_Generate_TLS.yml` |
| **Telco** | **Conditional, tested durability claim** (§3), quorum commit option, failover budget as arithmetic, N+1 rules, evidence gates | §2.2, §3, §5.2, R1 |
| **Fintech** | TLS/mTLS in R1, PITR drills, single failover authority, **AGPL verdict before spend**, honest RPO language for the risk committee | R0/R1, §3 |

---

## 8. What stays unchanged

The Patroni + etcd foundation, pgBackRest with scheduled backups and repo2,
the auto-tuning algorithm and its guard rails, the canary/split-brain tooling,
the health monitor, the TLS machinery. Only the access plane moves — and only
if R0 says it should.

---

## 9. Verified fact base (re-checked 2026-12-09, primary sources)

| Claim | Source | Status |
|---|---|---|
| Patroni `GET /read-only` includes the primary; `/read-only-quorum` and `/read-only-sync` exist; `/replica?lag=` documented | Patroni REST API docs | ✓ verified |
| "synchronous_mode does not guarantee multi node durability… primary will still accept writes" | Patroni replication_modes.rst | ✓ verified — unconditional RPO 0 is withdrawn |
| `synchronous_mode: quorum` exists; ANY-N semantics; "any subset of voters that can achieve quorum includes at least one node with the latest successful commit" | Patroni replication_modes.rst | ✓ verified |
| failsafe_mode: primary continues only if **ALL** known members acknowledge via REST; one non-responder → demote; covers DCS-only faults, not node loss | Patroni dcs_failsafe_mode docs | ✓ verified — rev. 2's breadth corrected |
| PgBouncer peering (`[peers]` + `peer_id`) fixes so_reuseport cancel-request misrouting; budgets are per instance | PgBouncer docs/community | ✓ verified |
| PgBouncer ≥ 1.21 protocol-level prepared statements in transaction mode | PgBouncer release notes | ✓ verified |
| PgDog AGPL-3.0; beta per autobase README; prebuilts need glibc 2.39+ (source/Docker/Helm exist) | GitHub API, autobase README, docs.pgdog.dev | ✓ verified |
| `exclude_primary` isolates the primary; manual transactions route to the primary | docs.pgdog.dev | ✓ verified |
| Datadog PG Proxy: `DataDog/pg-proxy`, Apache-2.0, Go transaction pooler with opt-in dynamic read routing | datadoghq.com blog, GitHub API, InfoQ | ✓ verified |
| HAProxy detection = `inter × fall` before `shutdown-sessions` acts | HAProxy documented behaviour | ✓ principle verified; exact window measured in R1 |
| Whether `/read-only` honours `lag=` | **unverified** | R1 test item |
| vip-manager behaviour when etcd is unreachable | **unverified** | chaos-scenario-5 test item |
| PgDog replica-ban timing | reported, unconfirmed | R1b test item against the pinned version |

**Rev. 2 errors withdrawn:** unconditional "RPO 0"; "sessions cut the moment
its role changes" (detection takes `inter × fall`); failsafe_mode presented as
covering more than DCS-only faults; PgDog platform/licence framed as absolute
vetoes rather than priced entry conditions; the missing PgBouncer peering
requirement; the missing prepared-statement driver caveat; unbounded staleness
on 5001 left implicit.
