# Architecture Roadmap — the next generation of this cluster

**Date:** 2026-12-09 (rev. 5) · **Status: hypothesis, gated by evidence — not a decision yet**
**Supersedes:** the access-layer half of [telco-grade-improvement-plan.md](telco-grade-improvement-plan.md) §5 (Phase 3 decision)
**Rev. 5 incorporates:** four external reviews plus re-verification of every load-bearing
claim against primary sources (§10). New in this revision: the ClickHouse result
reworded from "benchmark-backed" to **pattern-validated** (its topology doesn't
transfer), `MemoryMax` reframed as a blast-radius control with **early input
limits** as the real defence (PgBouncer's own CVE-2026-107348 proves the point),
peering pinned to exact versions, PgDog's team-size risk added to R0, and every
fact-base row given a named source.

> **Framing:** the **default track is HAProxy + PgBouncer** — boring, proven,
> fully sized, pattern-validated at fleet scale. **PgDog is a gated candidate**
> with priced entry conditions. **PgCat is rejected** (§2). **Durability is a
> conditional claim**, never an unconditional "RPO 0" (§4).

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
| Connection multiplexing | ✓ transaction mode; **fleet pattern-validated** (§3.3) | ✓ transaction mode | ✗ one forked child per client session |
| Read/write split | by port — two endpoints | transparent, SQL-aware | transparent, misclassification risk |
| Platform | any Linux | prebuilts need **glibc 2.39+**; source/Docker/Helm exist — packaging constraint with supply-chain cost, not a veto | any Linux |
| Licence | MIT / BSD-style | **AGPL-3.0** — the licence permits internal use; the gate is corporate policy | permissive |
| Maturity | ~decade of production use | **pre-1.0, beta**; funded ($5.5M seed, June 2026) but **a very small team** (PitchBook lists 1 employee; secondary reporting ~3) — a vendor-response risk distinct from funding | very high |

**Standing correction:** pgpool's connection cap is raisable (`num_init_children`,
at memory cost). The real gap is the absence of transaction-level multiplexing.

---

## 2. Rejected alternatives, and how to read pooler comparisons

**PgCat — rejected.** Three verified reasons:

1. **Open CVE, no fixed version in the record as of 2026-12-09:** CVE-2026-147434
   — PgCat through 1.2.0, unbounded memory allocation in `read_message`;
   authenticated clients send oversized message-length headers (~2 GiB
   allocations each) and deny service to all clients. Re-check for a fix before
   this is ever revisited.
2. **Abandonment signal:** an open GitHub issue titled *"This repo is abandoned
   since ~May 2025"* (a user claim, not a maintainer statement — but the
   release-request trail on the same list goes back to June 2025).
3. **Superseded by design:** PgDog is PgCat's successor by the same author; the
   2026 pooler roundups don't shortlist PgCat.

**How to read the comparisons:** the upsystems.net pooler review is consultancy
content — a sales page, not neutral research (its own default, PgBouncer +
Patroni + HAProxy, happens to match ours). PgDog's comparison page is
vendor-written — a feature list, not evidence. Both are cited only where their
claims were independently verified.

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

### 3.2 Every pooler is an untrusted-network component — defence in layers

A pooler parses attacker-reachable wire protocol. PgCat's CVE-2026-147434 and
**PgBouncer's own CVE-2026-107348** (integer overflow in packet-buffer growth,
versions 1.21.0–1.26.0, exploitable when `ignore_startup_parameters` is
non-empty; a related oversized-packet-header hang is reachable pre-auth since
1.23.0) prove this applies to the default pooler too. Whichever pooler wins:

1. **Pinned, patched version** — PgBouncer pinned to one release **at or above
   the CVE-2026-107348 fix**, checked against CVE feeds every upgrade.
2. **Early input limits — the real DoS defence:** `max_packet_size` set well
   below its default of 2147483647 (2 GB — effectively unlimited; one packet
   is one query or one result-set row), plus tight `client_login_timeout` and
   `query_wait_timeout`. Oversized input is rejected at the door.
3. **`MemoryMax=` / `MemoryHigh=` — a blast-radius control, not a DoS cure:**
   an OOM-killed pooler still drops that node's client connections, and an
   attacker can repeat that. MemoryMax guarantees the *database host* survives;
   the availability defence is layer 2 plus the fleet (other nodes' poolers
   keep serving) plus HAProxy pulling the dead instance.
4. **Non-root execution** with a minimal capability set — the pattern this
   repo already used for pgpool (`User=postgres`, no `CAP_DAC_OVERRIDE`), now
   applied to the PgBouncer and HAProxy units in
   `playbooks/10_Deploy_HAProxy_PgBouncer.yml`.
5. **Network placement:** only LB/app subnets and monitoring reach the pooler
   port; everything else dropped by the firewall allow-list (R1).

These are R1 acceptance criteria, and R1 includes a **chaos test that kills a
pooler instance under load and measures the client-visible gap** — the
availability consequence of layer 3 must be known, not assumed.

### 3.3 The PgBouncer fleet — peered, budgeted per instance, pattern-validated

- **Peering, with exact version facts:** introduced in PgBouncer **1.19.0**
  (2023-05-04, pgbouncer.org changelog); the `peer_id` cancellation-token
  encoding **changed at the v1.21.0 boundary** (changelog #945), so peering
  between versions only works on one side of it. **The fleet pins ONE
  version** — ≥ 1.21 (prepared statements + current encoding) and ≥ the
  CVE-2026-107348 fix. With `so_reuseport`, a cancel request can land on a
  process that doesn't own the query; peering (`[peers]` + unique `peer_id`
  per instance, pgbouncer.org config docs) forwards it to the owner.
  Non-negotiable.
- **Pattern-validated, not capacity-claimed:** ClickHouse's published
  measurement used a **dedicated 16-vCPU pooler box, a separate Postgres box,
  and a third load driver (pgbench, select-only)** — a single PgBouncer
  process peaked ~87k TPS while a peered fleet of 16 reached ~336k TPS (~4×),
  with Postgres and the load generator becoming the limit. That validates the
  fleet pattern; it is **not** a capacity number for us — our pooler shares
  each node with PostgreSQL, Patroni, etcd and HAProxy. **R1 measures fleet
  throughput on our co-located nodes** and sizes the instance count from
  that, via the existing `sz_pgb_instances` formula.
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
HAProxy detects the role change**, which takes `inter × fall` (HAProxy
Configuration Manual, health-check semantics) — with the telco plan §5
defaults (`inter 1s fall 2`) about 2 s; with looser checks up to ~9 s. The
client-visible write gap:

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
| **`synchronous_mode: quorum`** (EVALUATED — now the default, see below) | `ANY N` of the standbys; verified property: *"any subset of voters that can achieve quorum includes at least one node with the latest successful commit"* | a slow standby is covered by the other; blocks only when no voters remain |

> **R1 result (2026-12-10, live lab):** quorum commit wins on every axis —
> 452 TPS / 8.8 ms vs 388 TPS / 10.3 ms for FIRST-1 (+17% throughput,
> ~15% lower commit latency: the faster standby services each commit);
> 0 lost acknowledged commits across 10 hard-crash failovers; and with
> one standby killed, writes continued while Patroni forced
> `synchronous_standby_names` to `ANY 1 (<remaining standby>)` — a
> FIRST-1 cluster would have silently dropped to async. The example
> variables now default to `"quorum"`.

For 3 nodes, either standby acknowledging suffices — **one standby failing
neither blocks writes nor opens an RPO window**. Strictly better than FIRST-1
here. R1 measures commit latency under both modes; the canary writer proves
the durability claim under single-failure chaos. Read interaction:
`/read-only-quorum` (verified) serves primary + quorum nodes only — 2-node
reads, in tension with constraint 3; resolved by the per-class policy (§5).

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
respond, it is demoted** (Patroni dcs_failsafe_mode docs). It covers DCS-only
faults (etcd process crash, slow etcd disk on a busy host). It does **nothing**
for node loss or a partition involving another member. Therefore:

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
| **Vendor support contract required — and can a ~1–3 person vendor answer at 3 a.m.?** (PitchBook lists 1 employee; funding ≠ staffing) | PgDog enterprise vs Percona/EDB paths |

**Gate:** the Phase 0 RTO/RPO sheet signed off — these numbers become the R1
gates, never "better than pgpool".

> **R0 status: partially blocked on organisational inputs** — peak
> connections, read/write ratio and stale-read tolerance per data class come
> from the operator's own workload, and the PgDog track additionally needs an
> AGPL legal verdict and a vendor-support decision. Nothing in the repo can
> answer those.

### R1 — Build the default track beside pgpool, harden it, measure it (1–2 weeks)

> **Implementation:** the build itself is automated —
> `playbooks/10_Deploy_HAProxy_PgBouncer.yml` (feature branch
> `feature/haproxy-pgbouncer-access-layer`) deploys the peered fleet, HAProxy
> and keepalived with every §3.2 hardening control, sized by the auto-tuning
> algorithm, on a second VIP beside the running pgpool. R1 therefore starts
> from a working side-by-side stack and spends its time on the measurements
> and gates below.

Deploy HAProxy + PgBouncer (peered fleet, §3.2 hardening: pinned patched
version, `max_packet_size` below default, `MemoryMax`, non-root, firewall) on
new ports beside the running pgpool. **TLS and the firewall allow-list are
part of R1.** Chaos matrix against this track **alone**. Gates:

- hard-crash failover within the RTO target across **50 consecutive runs** —
  a *lab acceptance criterion* (zero failures in 50 runs bounds the failure
  rate near 6% at 95% confidence), **not an availability claim**; availability
  numbers come from the soak and, later, production SLA measurement;
- zero lost acknowledged commits (canary analyzer); zero split-brain samples;
- **24-hour soak** at 1.5× peak: stable checkpoints, no vacuum backlog,
  PgBouncer waiting clients ≈ 0, etcd fsync p99 < 10 ms;
- reads observed on all 3 nodes; stale-read count per class within tolerance;
- capacity: **fleet throughput measured on our co-located nodes** (not the
  ClickHouse number), sized from measured peak + agreed headroom;
- **pooler hardening verified:** pinned version ≥ the CVE-2026-107348 fix,
  `max_packet_size` enforced, `MemoryMax` OOM-kill behaviour tested, non-root
  confirmed;
- **pooler-instance kill under load:** client-visible gap measured (the
  availability cost of the memory-limit blast radius, §3.2).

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
rest. **Runbook:** [r2-cutover.md](operations/r2-cutover.md).

**"Rollback = repoint" no longer holds.** That assumed pgpool was still serving
clients to repoint *to*. R3 removed it, so the rollback must be chosen before
the cutover — the runbook §0 lays out the three real options and what each
costs. The honest summary: a rollback is now minutes, not seconds, and that is
the price of having removed the second access layer.

### R3 — Decommission pgpool (1 day) — **DONE**

Deleted the watchdog/scripts/reattach surface and dropped the pgpool
superuser. What the diff removed:

- `playbooks/04_Configure_Pgpool.yml` (pgpool.conf, pool_hba, pool_passwd,
  pcp.conf, watchdog, reattach timer) and the pgpool package install.
- `files/pgpool_role_signal.sh`, its `on_role_change` callback in patroni.yml,
  and `Optional_Configure_Switchover_Signal.yml` — the ~4 min switchover gap
  it existed to close no longer applies: HAProxy's `inter 1s fall 2` health
  checks handle role changes.
- The `pgpool` postgres superuser from the Patroni `users:` block.
- Watchdog/PCP checks in the health monitor → access-layer unit + port
  contract checks, with `access_layer_*` Prometheus metrics.
- `sz_pgpool_*`, `pgpool_max_clients`, `pcp_*`, `wd_*`, `vip_address` and the
  per-OS pgpool paths from the sizing algorithm and `variables.yaml.example`.
- `step3_setup.sh` / `step4_observer.sh` (hardcoded the pgpool VIP/ports).

`site.yml` deploys playbook 10 in its place. The sizing consequence is the
point: without pgpool's `num_init_children x max_pool` worst case,
`max_connections` drops to the plan's 100/100/242 for 4/16/64 cores and
`work_mem` rises (34/68/159 MB), re-verified in `tests/sizing_selftest.yml`.

### R4 — Keep-up cadence (ongoing)

- **Scheduled full-deploy CI** (autobase's pattern): boots a 3-node lab,
  runs `site.yml`, scripted failover with the canary writer.
  - Landed first step: `tests/integration/` runs the access layer end to end
    in containers on every PR (real configs extracted from playbook 10,
    `psql -> haproxy -> pgbouncer -> postgres`, 17 behavioural assertions).
    It is mutation-checked, and it deliberately does **not** replace the lab
    gates for failover timing, cancel forwarding, VIP or systemd hardening —
    see the runbook §4.6 for the split.
  - Still to come: a scheduled 3-node lab run with the canary writer.
- Quarterly landscape review — the watch list:
  - **PgDog**: production-ready release? prebuilt platform floor shed? licence
    unchanged? team grown beyond single digits?
  - **Datadog PG Proxy** — serious entrant, with caveats: the blog reports
    **4 trillion queries/month** at Datadog; the repo LICENSE is Apache-2.0
    (verified from the LICENSE file). But **the internal load-shedding and
    autoscaling controls that make it overload-safe at Datadog are not in
    the open-source release** (per the blog and InfoQ) — which matters
    because §3.2 treats overload protection as a security control; and per
    Datadog developers (via InfoQ) it does **not** handle libpq 17 direct
    TLS with ALPN today. Watch for API-stability commitments and
    non-Datadog production stories.
  - **PgCat**: only if a fixed release answers CVE-2026-147434 AND maintenance
    resumes — otherwise it stays rejected.
  - PgBouncer/Patroni/PostgreSQL minors and CVEs (CVE-2026-107348 is the
    reminder to pin-and-patch the default too).
- Quarterly restore + DR promotion drills (telco plan §8 gates).

---

## 8. Audience deliverables

| Audience | What wins them | Where it comes from |
|---|---|---|
| **DevOps** | Explicit port contract, peered fleet, Prometheus everywhere, CI that deploys, one-command TLS | §3, R1, R4, `09_Generate_TLS.yml` |
| **Telco** | **Conditional, tested durability claim** (§4), quorum commit option, failover budget as arithmetic, N+1 rules, evidence gates | §3.4, §4, §6.2, R1 |
| **Fintech** | TLS/mTLS in R1, PITR drills, single failover authority, **AGPL verdict before spend**, honest RPO language, **layered pooler DoS defence** | R0/R1, §4, §3.2 |

---

## 9. What stays unchanged

The Patroni + etcd foundation, pgBackRest with scheduled backups and repo2,
the auto-tuning algorithm and its guard rails, the canary/split-brain tooling,
the health monitor, the TLS machinery. Only the access plane moves — and only
if R0 says it should.

---

## 10. Verified fact base (re-checked 2026-12-09; every row names its source)

| Claim | Source | Status |
|---|---|---|
| Patroni `GET /read-only` includes the primary; `/read-only-quorum`, `/read-only-sync` exist; `/replica?lag=` documented | patroni.readthedocs.io REST API page | ✓ verified |
| "synchronous_mode does not guarantee multi node durability… primary will still accept writes" | Patroni docs/replication_modes.rst | ✓ verified — unconditional RPO 0 withdrawn |
| `synchronous_mode: quorum`; ANY-N; the quorum-voter property | Patroni docs/replication_modes.rst | ✓ verified |
| failsafe_mode: continues only if **ALL** members acknowledge via REST; DCS-only faults, not node loss | Patroni docs/dcs_failsafe_mode.rst | ✓ verified |
| PgBouncer peering: introduced **1.19.0** (2023-05-04); `peer_id` encoding changed at the **v1.21.0** boundary (#945); `[peers]`/`peer_id` config | pgbouncer.org changelog + config.html | ✓ verified — fleet pins one version |
| PgBouncer `max_packet_size`: exists, **default 2147483647** (2 GB) | pgbouncer.org config.html | ✓ verified — set well below default |
| PgBouncer CVE-2026-107348: packet-buffer integer overflow, 1.21.0–1.26.0, exploitable when `ignore_startup_parameters` non-empty; related pre-auth packet-header hang since 1.23.0 | pgbouncer.org changelog | ✓ verified — pin ≥ the fixed release |
| Peered so_reuseport fleet ~336k TPS vs ~87k single (~4×) — **on a dedicated 16-vCPU pooler box, separate Postgres box, select-only pgbench** | clickhouse.com engineering blog | ✓ verified — **pattern validation, not our capacity**; R1 measures co-located |
| PgCat CVE-2026-147434 (memory exhaustion, through 1.2.0, no fixed version in the record as of 2026-12-09) | OSV / Vulncheck advisory | ✓ verified — date-stamped, re-check |
| PgCat abandonment signal: open issue "This repo is abandoned since ~May 2025" (user claim); release requests back to June 2025 | postgresml/pgcat issue list | ✓ verified as an open signal, not a maintainer statement |
| PgDog: AGPL-3.0; beta per autobase README; prebuilts glibc 2.39+; `exclude_primary`; manual transactions → primary; $5.5M seed (Basis Set/YC/Pioneer Fund, June 2026); **PitchBook lists 1 employee** | GitHub API; autobase README; docs.pgdog.dev; pgdog.dev funding post; PitchBook | ✓ verified |
| Datadog PG Proxy: **4 trillion queries/month** (blog wording); **Apache-2.0** (LICENSE file, verified); internal load-shedding/autoscaling **not in the OSS release**; libpq 17 direct TLS with ALPN **not handled today** (Datadog developers, via InfoQ) | datadoghq.com blog (primary); DataDog/pg-proxy LICENSE (primary); InfoQ | ✓ verified with caveats — watch list |
| HAProxy detection = `inter × fall` before `shutdown-sessions` acts | HAProxy Configuration Manual, health-check semantics | ✓ principle verified; exact window measured in R1 |
| Non-root pooler units applied in this repo | `playbooks/10_Deploy_HAProxy_PgBouncer.yml` (`User=postgres`, `MemoryMax`, `NoNewPrivileges`); the pgpool equivalent was removed with playbook 04 in R3 | ✓ in-repo, checkable |
| Whether `/read-only` honours `lag=` | — | **unverified — R1 test item** |
| vip-manager behaviour when etcd is unreachable | — | **unverified — chaos-scenario-5 test item** |
| PgDog replica-ban timing | — | **unverified — R1b test item against the pinned version** |

**Rev. 4 overreaches corrected in rev. 5:** "benchmark-backed" →
**pattern-validated** (the ClickHouse topology — dedicated boxes, select-only —
does not transfer to co-located nodes; R1 now measures our own fleet
throughput); `MemoryMax` presented as DoS prevention → **reframed as a
blast-radius control with early input limits (`max_packet_size`,
login/query-wait timeouts) as the real defence**, plus a pooler-kill chaos
test; PgDog team-size risk missing from R0 → added (PitchBook: 1 employee);
peering/HAProxy fact rows vague → exact versions and doc pages named;
PG Proxy "4T messages" → **"4 trillion queries"** (the blog's wording) with
the load-shedding-not-in-OSS and ALPN caveats; "50 consecutive runs" now
labelled a lab acceptance criterion (~6% bound), not an availability claim.
