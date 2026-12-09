# Architecture Roadmap — the next generation of this cluster

**Date:** 2026-12-09 (rev. 4) · **Status: hypothesis, gated by evidence — not a decision yet**
**Supersedes:** the access-layer half of [telco-grade-improvement-plan.md](telco-grade-improvement-plan.md) §5 (Phase 3 decision)
**Rev. 4 incorporates:** three external reviews plus re-verification of every load-bearing
claim against primary sources (§10). New in this revision: PgCat moved to the rejected
list (verified abandonment signal + open CVE), poolers treated as untrusted-network
components with explicit hardening, the ClickHouse peered-fleet benchmark cited for
the default track, and precise sourcing for every fact-base row.

> **Framing:** the **default track is HAProxy + PgBouncer** — boring, proven, fully
> sized, and now benchmark-backed at fleet scale. **PgDog is a gated candidate** with
> priced entry conditions. **PgCat is rejected** (§2). **Durability is a conditional
> claim**, never an unconditional "RPO 0" (§4).

---

## 1. The hard constraints and what satisfies them

1. **Strictly 3 nodes** — no extra machines today.
2. **HA + failover** — Patroni remains the *only* promotion authority.
3. **Reads served by all 3 nodes** (primary included) — *with the staleness
   consequence stated honestly (§5).*

| Requirement | HAProxy + PgBouncer (default) | PgDog (candidate) | pgpool-II (today) |
|---|---|---|---|
| 3-node co-located | ✓ | ✓ | ✓ |
| Single failover authority | ✓ REST checks follow Patroni | ✓ health checks follow Patroni | ✗ watchdog = second quorum system |
| Reads from all 3 nodes | ✓ Patroni `GET /read-only` (verified: includes the primary) | ✓ primary in read pool by default | ✓ (its one genuine strength) |
| Connection multiplexing | ✓ transaction mode; **fleet-benchmarked** (§3.3) | ✓ transaction mode | ✗ one forked child per client session |
| Read/write split | by port — two endpoints | transparent, SQL-aware | transparent, misclassification risk |
| Platform | any Linux | prebuilts need **glibc 2.39+**; source/Docker/Helm exist — a packaging constraint with supply-chain cost, not a veto | any Linux |
| Licence | MIT / BSD-style | **AGPL-3.0** — the licence permits internal use; the gate is corporate policy | permissive |
| Maturity | ~decade of production use | **pre-1.0, beta** (autobase's README); funded ($5.5M seed, June 2026) with weekly-release velocity — pin and rehearse upgrades | very high |

**Standing correction:** pgpool's connection cap is raisable (`num_init_children`,
at memory cost). The real gap is the absence of transaction-level multiplexing.

---

## 2. Rejected alternatives, and how to read pooler comparisons

**PgCat — rejected.** Three verified reasons:

1. **Open CVE with no fixed version in the record:** CVE-2026-147434 — PgCat
   through 1.2.0, unbounded memory allocation in `read_message`; authenticated
   clients send oversized message-length headers (~2 GiB allocations each) and
   deny service to all clients. Published 2026-12; check for a fix before this
   is ever revisited.
2. **Abandonment signal:** an open GitHub issue titled *"This repo is abandoned
   since ~May 2025"* (a user claim, not a maintainer statement — but the release
   request trail on the same list goes back to June 2025).
3. **Superseded by design:** PgDog is PgCat's successor by the same author; the
   2026 pooler roundups don't shortlist PgCat. There is no reason to adopt the
   predecessor of the tool we already track as a candidate.

**How to read the comparisons:** the upsystems.net pooler review is consultancy
content — a sales page, not neutral research (its own default, PgBouncer +
Patroni + HAProxy, happens to match ours). PgDog's comparison page is
vendor-written — a feature list, not evidence. Neither changes the decision;
both are cited only where their claims were independently verified.

---

## 3. Target architecture — default track (strictly 3 nodes)

```
                        apps (one VIP, three ports)
                                  │
                     VIP 192.168.122.200 (keepalived, tracks the
                     local HAProxy health; two-VIP/ECMP option in §6)
                                  │
        ┌─────────────────────────┼─────────────────────────┐
        │ db1 (primary)           │ db2 (sync standby)      │ db3 (replica)
        │ HAProxy :5000 write     │  (identical stack on every node)
        │         :5001 read-all  │
        │         :5002 session    │
        │ PgBouncer xN :6432      │  (peered so_reuseport fleet, §3.3)
        │            :6433 sess   │
        │ PostgreSQL 16 + Patroni ◄┼── streaming + slots ──►
        │ etcd (own NVMe, CPU res)│
        └─────────────────────────┴─────────────────────────┘
              pgBackRest repo host + S3 repo2 · Prometheus on every layer
```

### 3.1 Port contract

| Port | Purpose | Health check |
|------|---------|--------------|
| 5000 | **writes** — primary only | Patroni `GET /primary` |
| 5001 | **reads — all 3 nodes** | Patroni `GET /read-only` (includes the primary) |
| 5002 | session-mode pool + direct 5432 (replication, session-state apps, backups) | `GET /primary` |
| 6432 / 6433 | PgBouncer transaction / session pools (local, peered fleet) | local check service |

### 3.2 Every pooler is an untrusted-network component — hardening is not optional

The PgCat CVE is the concrete reminder: a pooler parses attacker-reachable
wire protocol, and a memory-exhaustion bug takes the whole access plane down.
Whichever pooler wins — PgBouncer today, PgDog if it ever clears its gates —
the systemd unit gets, without exception:

- **a pinned, patched version** (checked against the CVE feeds each upgrade);
- **`MemoryMax=`** (an explicit memory limit — the pooler must OOM-kill itself,
  never the database host) plus `MemoryHigh=` as the soft ceiling;
- **non-root execution** with a minimal capability set (the pattern already
  applied to pgpool in this repo);
- **network placement:** only the LB/app subnets and monitoring reach the
  pooler port; everything else is dropped by the firewall allow-list (R1).

These are R1 acceptance criteria, not hardening afterthoughts.

### 3.3 The PgBouncer fleet — peered, budgeted per instance, benchmark-backed

- PgBouncer is single-threaded; the sizing algorithm computes the instance
  count (`sz_pgb_instances`, `so_reuseport`). With multiple processes, **a
  cancel request can land on a process that doesn't own the query** — the fix
  is PgBouncer **peering** (`[peers]` + unique `peer_id` per instance).
  Non-negotiable for the fleet.
- **Fleet scale is measured, not hoped for:** ClickHouse's published benchmark
  (16-core box): a single PgBouncer process peaks ~87k transactions/s and
  degrades under load; a **peered `so_reuseport` fleet reaches ~336k
  transactions/s (~4×), with PostgreSQL and the load generator becoming the
  limit** — the pooler stops being the bottleneck. "Rust-based is faster" is
  not an argument against this: the fleet pattern already scales past the
  database on commodity cores.
- **Every budget is per instance:** `max_client_conn`, `default_pool_size`,
  `reserve_pool_size` apply to each process — the sizing asserts multiply by
  the instance count (the guard rails already do; keep it that way).
- **Prepared statements:** PgBouncer ≥ 1.21 tracks protocol-level named
  prepared statements in transaction mode (`max_prepared_statements`). Test
  every driver/ORM against the pinned version in R1; SQL-level
  `PREPARE`/`EXECUTE` text is still not rewritten.
- Session-state apps (SET, advisory locks, LISTEN, temp tables) use the
  session-mode pool on 5002/6433 — the two-pool pattern from the telco plan §5.

### 3.4 Failover budget — stated as arithmetic, not magic

`on-marked-down shutdown-sessions` cuts a demoted node's sessions **after
HAProxy detects the role change**, which takes `inter × fall` — with the
telco plan §5 defaults (`inter 1s fall 2`) about 2 s; with looser checks
(e.g. `inter 3s fall 3`) up to ~9 s. The client-visible write gap:

```
Patroni detection + promotion (ttl 20 / loop_wait 5 → ~15–25 s)
+ HAProxy detection (inter × fall)
+ client reconnect + retry
```

Tune `inter`/`fall` against REST-API load and **measure the whole budget in
R1**. The real contract with clients is behaviour: **retry with backoff,
idempotent writes, driver connect/read timeouts** (libpq `target_session_attrs`,
JDBC `targetServerType`) — a hard application requirement, tested by the
canary writer.

---

## 4. Durability — the honest statement, and the quorum-commit option

**What we will NOT claim:** unconditional "RPO 0". Patroni's own docs: *"Turning
on synchronous_mode does not guarantee multi node durability of commits under
all circumstances. When no suitable standby is available, primary server will
still accept writes, but does not guarantee their replication."*

**What we will claim, after configuration and testing:** *"zero acknowledged-commit
loss under any single failure, with strict or quorum commit configured."*

| Mode | Behaviour | Trade-off |
|---|---|---|
| `synchronous_mode: true` (today) | FIRST-1 sync standby; falls back to async if none | RPO window on sync-standby loss |
| `+ synchronous_mode_strict` | blocks writes without a sync standby | write-availability loss; edge cases remain |
| **`synchronous_mode: quorum`** (evaluate in R1) | `ANY N` of the standbys; verified property: *"any subset of voters that can achieve quorum includes at least one node with the latest successful commit"* | a slow standby is covered by the other; blocks only when no voters remain |

For 3 nodes, quorum commit means either standby acknowledging suffices —
**one standby failing neither blocks writes nor opens an RPO window**.
Strictly better than FIRST-1 for this topology. R1 measures commit latency
under both modes; the canary writer proves the durability claim under
single-failure chaos. Read interaction: `/read-only-quorum` (verified) serves
primary + quorum nodes only — 2-node reads, in tension with constraint 3;
resolved by the per-class policy (§5).

---

## 5. Read routing — the staleness contract, per data class

- **5001 (`/read-only`) serves reads from all 3 nodes, including the async
  third — whose staleness is unbounded by default.** R1 test items: whether
  `/read-only` honours the `lag=` parameter (documented for `/replica` and
  `/async`, unverified for `/read-only`), or switch the listener to
  `/read-only-quorum` and accept 2-node reads for latency-sensitive classes.
- **Charging, balance and read-your-writes reads go to 5000** — per data
  class, from the Phase 0 requirements sheet. Same policy as under pgpool.
- **Reads on the primary compete with the telco write path.** Measure the
  p99 write impact of read traffic on 5001 in R1. If it bites, the HAProxy
  `backup` option exists — but it conflicts with constraint 3, so it is a
  measured decision, not a default.

---

## 6. etcd co-location, the VIP, and N+1 reality

### 6.1 etcd — a condition, with failsafe_mode stated precisely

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

### 6.2 N+1, not N+2 — the operational rule

With 3 nodes, **one node failing while another is in maintenance takes out
quorum for both etcd and Patroni at once.** Hard runbook rule: never take a
second node into maintenance while one is down; if the window cannot wait,
spin up the etcd witness VMs first. HA is not DR — the cross-site standby
cluster and the restore/promotion drills from the telco plan §8 remain hard
gates, unchanged by anything in this roadmap.

### 6.3 The VIP — decided by chaos testing

- **keepalived tracking HAProxy health (default):** a hung access layer *is*
  detected; VRRP floats an address only — not a failover authority.
- **vip-manager (alternative):** one consensus authority, but traffic funnels
  through the leader node's HAProxy (two idle), a hung HAProxy with healthy
  Postgres is invisible to it, and its behaviour when etcd is unreachable is
  **unverified — chaos scenario 5 records what happens to the VIP**.
- **Capacity:** one VIP funnels all client traffic through one HAProxy node.
  HAProxy nodes are identical and stateless, so **two VIPs or ECMP are safe**
  and are an R1 measurement item for heavy read traffic.
- Multi-host connection strings remain the no-VIP option for modern apps.

---

## 7. Migration plan — phased, gated, sequential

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

Deploy HAProxy + PgBouncer (peered fleet, §3.2 hardening: pinned version,
`MemoryMax`, non-root, firewall) on new ports beside the running pgpool.
**TLS and the firewall allow-list are part of R1.** Chaos matrix against this
track **alone**. Gates:

- hard-crash failover within the RTO target across **50 consecutive runs**;
- zero lost acknowledged commits (canary analyzer); zero split-brain samples;
- **24-hour soak** at 1.5× peak: stable checkpoints, no vacuum backlog,
  PgBouncer waiting clients ≈ 0, etcd fsync p99 < 10 ms;
- reads observed on all 3 nodes; stale-read count per class within tolerance;
- capacity: measured peak + agreed headroom;
- **pooler hardening verified:** pinned version, `MemoryMax` enforced and
  OOM-kill behaviour tested, non-root confirmed.

R1 measurements (beyond the gates): the full failover budget end-to-end ·
**quorum commit vs FIRST-1** (commit p50/p99, canary durability under
single-standby failure, strict-mode write-block) · read-side reality
(`/read-only` lag support, stale-read counts, **write-path impact of primary
reads**, one-VIP HAProxy saturation and the two-VIP/ECMP comparison) · driver
matrix (prepared statements, cancels via peering, session state).

### R1b — PgDog candidate track (only if R0 relevance + entry conditions clear)

Same harness, same gates, run after the default track's numbers — plus the
PgDog-specific tests: replica TCP-kill ban time (reported issue, verify against
the pinned version) · primary-crash write-reroute timing · 10k write-then-read
stale-read count · **measured read distribution** (manual transactions route
to the primary — ORM-wrapped workloads may land most reads there anyway) ·
access-layer kill on the VIP node · etcd quorum vs VIP · **version pin +
upgrade rehearsal** (weekly-release velocity makes this mandatory). **Adopt
only if it beats the default track on the same gates.**

### R2 — Shadow and cutover (1 week)

Mirror traffic, compare latency/errors, move one non-critical app, then the
rest. Rollback = repoint.

### R3 — Decommission pgpool (1 day)

Delete the watchdog/scripts/reattach surface, drop the pgpool superusers.
The diff is the evidence.

### R4 — Keep-up cadence (ongoing)

- **Scheduled full-deploy CI** (autobase's pattern): boots a 3-node lab,
  runs `site.yml`, scripted failover with the canary writer.
- Quarterly landscape review — the watch list:
  - **PgDog**: production-ready release? prebuilt platform floor shed? licence
    terms unchanged? (Funded — $5.5M seed from Basis Set/YC/Pioneer Fund,
    June 2026 — weekly velocity; pre-1.0 as of 0.1.x.)
  - **Datadog PG Proxy** (`DataDog/pg-proxy`, Apache-2.0, Go transaction
    pooler with opt-in dynamic read routing; 4T messages/month at Datadog):
    a serious new entrant — watch for API-stability commitments and
    production stories outside Datadog.
  - **PgCat**: only if a fixed release answers CVE-2026-147434 AND maintenance
    resumes — otherwise it stays rejected.
  - PgBouncer/Patroni/PostgreSQL minors; the ClickHouse fleet pattern for
    capacity headroom.
- Quarterly restore + DR promotion drills (telco plan §8 gates).

---

## 8. Audience deliverables

| Audience | What wins them | Where it comes from |
|---|---|---|
| **DevOps** | Explicit port contract, peered fleet, Prometheus everywhere, CI that deploys, one-command TLS | §3, R1, R4, `09_Generate_TLS.yml` |
| **Telco** | **Conditional, tested durability claim** (§4), quorum commit option, failover budget as arithmetic, N+1 rules, evidence gates | §3.4, §4, §6.2, R1 |
| **Fintech** | TLS/mTLS in R1, PITR drills, single failover authority, **AGPL verdict before spend**, honest RPO language, **pooler memory limits as DoS defence** | R0/R1, §4, §3.2 |

---

## 9. What stays unchanged

The Patroni + etcd foundation, pgBackRest with scheduled backups and repo2,
the auto-tuning algorithm and its guard rails, the canary/split-brain tooling,
the health monitor, the TLS machinery. Only the access plane moves — and only
if R0 says it should.

---

## 10. Verified fact base (re-checked 2026-12-09, primary sources)

| Claim | Source | Status |
|---|---|---|
| Patroni `GET /read-only` includes the primary; `/read-only-quorum`, `/read-only-sync` exist; `/replica?lag=` documented | Patroni REST API docs | ✓ verified |
| "synchronous_mode does not guarantee multi node durability… primary will still accept writes" | Patroni replication_modes.rst | ✓ verified — unconditional RPO 0 withdrawn |
| `synchronous_mode: quorum`; ANY-N; the quorum-voter property | Patroni replication_modes.rst | ✓ verified |
| failsafe_mode: continues only if **ALL** members acknowledge via REST; DCS-only faults, not node loss | Patroni dcs_failsafe_mode docs | ✓ verified |
| PgBouncer peering (`[peers]` + `peer_id`) fixes so_reuseport cancel misrouting; budgets per instance; ≥ 1.21 prepared statements | PgBouncer docs/community | ✓ verified |
| Peered so_reuseport PgBouncer fleet: ~87k TPS single → ~336k TPS fleet (~4×) on 16 cores, PG becomes the limit | ClickHouse engineering blog | ✓ verified |
| PgCat CVE-2026-147434: memory exhaustion via oversized message-length headers, through 1.2.0, no fixed version in the record | OSV/Vulncheck advisory | ✓ verified |
| PgCat abandonment signal: open issue "This repo is abandoned since ~May 2025" (user claim); release requests back to June 2025 | postgresml/pgcat issue list | ✓ verified as an open signal, not a maintainer statement |
| PgDog: AGPL-3.0 (GitHub API); beta per autobase README; prebuilts need glibc 2.39+; `exclude_primary`; manual transactions → primary; $5.5M seed (Basis Set/YC/Pioneer Fund, June 2026) | GitHub API, autobase README, docs.pgdog.dev, pgdog.dev funding post | ✓ verified |
| Datadog PG Proxy exists, Apache-2.0, Go transaction pooler, opt-in dynamic read routing | **Datadog engineering blog (primary) + GitHub API licence check (primary)** | ✓ verified; API-stability caveat is reported, not yet verified — watch list |
| HAProxy detection = `inter × fall` before `shutdown-sessions` acts | HAProxy documented behaviour | ✓ principle verified; exact window measured in R1 |
| Whether `/read-only` honours `lag=` | — | **unverified — R1 test item** |
| vip-manager behaviour when etcd is unreachable | — | **unverified — chaos-scenario-5 test item** |
| PgDog replica-ban timing | — | **unverified — R1b test item against the pinned version** |

**Rev. 3 errors/omissions corrected in rev. 4:** PgCat absent from the
alternatives analysis (now rejected with the CVE and abandonment signal);
poolers not treated as untrusted-network components (now `MemoryMax`, pinned
versions, firewall placement as R1 gates); the fleet-capacity argument left
implicit (now benchmark-backed); PG Proxy sourcing imprecise (now primary
sources named, stability caveat flagged as reported).
