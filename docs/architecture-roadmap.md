# Architecture Roadmap — the next generation of this cluster

**Date:** 2026-12-09 (rev. 2) · **Status: hypothesis, gated by evidence — not a decision yet**
**Supersedes:** the access-layer half of [telco-grade-improvement-plan.md](telco-grade-improvement-plan.md) §5 (Phase 3 decision)
**Rev. 2 incorporates:** external review of rev. 1, plus re-verification of every load-bearing claim (sources listed in §8).

> **Framing (corrected from rev. 1):** the **default track is HAProxy + PgBouncer** —
> the boring, proven, fully-sized pattern that the audit, the telco plan §5 and the
> independent pooler review all converge on. **PgDog is a gated candidate**, entered
> only if R0 proves you need what only it offers (transparent read/write split for
> apps that cannot take a second endpoint) AND its entry conditions clear. Rev. 1
> had this backwards; the verified facts in §8 are why.

---

## 1. The hard constraints and what satisfies them

Constraints (non-negotiable, from the project owner):

1. **Strictly 3 nodes** — no extra load-balancer or witness machines today.
2. **HA + failover** — Patroni remains the *only* promotion authority.
3. **Reads served by all 3 nodes** (primary included).

| Requirement | HAProxy + PgBouncer (default) | PgDog (candidate) | pgpool-II (today) |
|---|---|---|---|
| 3-node co-located | ✓ | ✓ | ✓ |
| Single failover authority | ✓ REST checks follow Patroni | ✓ health checks follow Patroni | ✗ watchdog = second quorum system |
| Reads from all 3 nodes | ✓ Patroni `GET /read-only` (verified: "like /replica, but also includes the primary") | ✓ primary in read pool by default | ✓ (its one genuine strength) |
| Connection multiplexing | ✓ PgBouncer transaction mode | ✓ transaction mode | ✗ one forked child per client session |
| Read/write split | by port — apps use two endpoints (or multi-host string) | transparent, SQL-aware — zero app changes | transparent, with misclassification risk |
| Platform support | any Linux | **glibc 2.39+ only: Debian 13, Ubuntu 24.04+, RHEL-family 10** (verified) — incompatible with this repo's RHEL 9 / Debian 12 targets | any Linux |
| Licence | MIT / BSD-style — no legal review needed | **AGPL-3.0** (verified) — blocked by many telco/fintech legal policies | permissive |
| Maturity | ~decade of production use | **beta** (autobase's own README: "currently in beta testing, default in Autobase 3.0") | very high |

**Correction from rev. 1:** pgpool's connection cap is *not* architectural —
`num_init_children` can be raised at memory cost. The real gap is the absence of
transaction-level multiplexing. Say that, and only that.

**Why PgDog is a candidate and not the default:** it is the only single component
that gives transparent read/write splitting with the primary in the read pool —
valuable *only* if you have applications that cannot adopt a second endpoint or a
multi-host connection string. Against that stand four verified facts: AGPL-3.0,
beta status, a platform floor above our documented distros, and a licence/legal
gate that fintech and telco must clear *before* any lab hour is spent on it.

---

## 2. Target architecture — default track (strictly 3 nodes)

```
                        apps (one VIP, three ports)
                                  │
                     VIP 192.168.122.200 (keepalived, tracks the
                     local HAProxy health — VIP independent of
                     DB leadership; vip-manager alternative in §5)
                                  │
        ┌─────────────────────────┼─────────────────────────┐
        │ db1 (primary)           │ db2 (sync standby)      │ db3 (replica)
        │ HAProxy :5000 write     │  (identical stack on every node)
        │         :5001 read-all  │
        │         :5002 session    │
        │ PgBouncer :6432 txn-pool│
        │            :6433 sess   │
        │ PostgreSQL 16 + Patroni ◄┼── streaming + slots ──►
        │ etcd (own NVMe, CPU res)│
        └─────────────────────────┴─────────────────────────┘
                                  │
              pgBackRest repo host + S3 repo2 (offsite)
              Prometheus: node, postgres, patroni /metrics,
              haproxy stats, pgbouncer admin, pgbackrest exporter
```

### Ports (explicit contract — DevOps-likable, auditable)

| Port | Purpose | Health check |
|------|---------|--------------|
| 5000 | **writes** — primary only | Patroni `GET /primary` |
| 5001 | **reads — all 3 nodes** | Patroni `GET /read-only` (includes the primary) |
| 5002 | session-mode pool + direct 5432 (replication, session-state apps, backups) | `GET /primary` |
| 6432 / 6433 | PgBouncer transaction / session pools (local to each node) | local check service |

`on-marked-down shutdown-sessions` on every listener: a demoted node's client
sessions are cut the moment its role changes — no stale-session writes.

### Failover sequence (hard crash of the primary)

1. Patroni leader key expires (ttl 20) → the **synchronous** standby promotes
   (~15–25 s, measured — never assumed).
2. HAProxy health checks flip the demoted node down; `shutdown-sessions` cuts
   stale sessions; writes land on the new primary.
3. keepalived moves the VIP only if the local HAProxy died — DB failover does
   not move the VIP at all (no coupling).
4. The old primary rejoins via pg_rewind; `/read-only` returns it to the read pool.

No watchdog, no failover scripts, no reattach timers, no sr_check. Every step
is a Prometheus metric and is provable with the canary writer + split-brain probe.

### Read routing rules (stated honestly)

- Reads on 5001 hit whichever of the 3 nodes answers `/read-only` — including
  the async third node. **Charging, balance and read-your-writes-sensitive reads
  go to 5000**, per data class, from the Phase 0 requirements sheet. This is a
  policy, not a pooler feature; it was true under pgpool and stays true here.
- PgBouncer transaction mode breaks session state (SET, advisory locks, LISTEN,
  temp tables) — session-state apps use 5002/6433. Same two-pool pattern the
  telco plan §5 prescribes; the canary writer catches violations in R1.

---

## 3. etcd co-location — the biggest remaining risk, treated as a condition

Strict 3 nodes means etcd stays on the DB hosts. `failsafe_mode` (on) covers
etcd being *unreachable*; it does NOT cover etcd being *slow* from disk or CPU
contention on a busy database host. Therefore, for any telco-grade claim:

1. **etcd gets its own NVMe volume** (never the data or WAL disk) — the
   volatile-storage guard already refuses tmpfs; extend it to refuse shared disks.
2. **CPU reservation** for the etcd process (systemd `CPUWeight=`,
   `IOSchedulingClass=realtime`).
3. **Measured, not assumed:** etcd WAL fsync p99 < 10 ms *under full database
   load* — a standing health-monitor metric with an alert, re-checked in every
   chaos run.
4. **The escape hatch, priced correctly:** decoupling DCS needs **three small
   VMs (2–4 vCPU, 8 GB)**, not a fourth big server. The `[etcd_nodes]` witness
   group is already supported by the playbooks. When a telco-grade sign-off
   demands DCS isolation, that is the ask — and it is a small one.

---

## 4. Sizing — the algorithm already covers both tracks

`group_vars/all/sizing.yml` computes the PgBouncer values today
(`sz_pgb_instances`, `sz_pgb_default_pool_size`, guard rails sized against the
CPU budget). The default track consumes them directly; the reconciliation
asserts pools fit `max_connections − 30` and memory ≤ 80% RAM. If PgDog is
ever entered, one `sz_pgdog_*` block reuses the same budget and the same
asserts. The sizing self-test keeps both profiles honest in CI.

---

## 5. The VIP — decided by chaos testing, not taste

| Option | Strength | Known weakness (test it, don't assume it) |
|---|---|---|
| **keepalived tracking HAProxy health** (default) | VIP independent of DB leadership; a hung HAProxy *is* detected | VRRP is a second protocol — but it floats an address only, it is not a failover authority |
| vip-manager (watches the Patroni leader key) | one consensus authority (audit's Option C) | all traffic funnels through the HAProxy on the leader node (two idle); a *hung* HAProxy with healthy Postgres is invisible to it; **behaviour when etcd is unreachable is unverified — chaos scenario 5 must record what happens to the VIP** (if it drops the VIP while failsafe_mode keeps the primary writable, it cancels failsafe_mode's benefit) |
| multi-host connection strings | no VIP layer at all | requires app changes; legacy telco apps often can't |

R1 runs chaos scenario 5 (etcd quorum loss) and "kill the access layer on the
VIP node" against the chosen option; the runbook records the observed behaviour.

---

## 6. Migration plan — phased, gated, sequential

> **R0 stop rule (explicit):** if measured peak concurrent connections fit
> comfortably inside the tuned pgpool ceiling and read scaling is adequate,
> the access layer is not your problem. Record the numbers, revisit quarterly.

### R0 — Baseline, requirements, and the track decision (1 week)

Run the existing tooling under real load (`tests/scripts/canary_writer.sh`,
`canary_analyze.sh`, `splitbrain_probe.sh`, the fault-injection harness).
Record: TPS, p99, failover duration, client-visible write gap, **peak
concurrent client connections**, and the read/write ratio.

**R0 exit criteria — the track decision is made here, on this checklist:**

| Question | Answer drives |
|---|---|
| Peak connections vs the tuned pgpool ceiling? | Whether to move at all (stop rule) |
| How many apps cannot take a second endpoint or a multi-host string? | > 0 → the PgDog candidate track becomes *relevant* |
| Stale-read tolerance per data class (charging = none)? | The 5000/5001 routing policy |
| **Legal verdict on AGPL-3.0** (telco/fintech policy) | Veto on the PgDog track — obtained BEFORE any lab hour |
| Platform: glibc ≥ 2.39 (Debian 13 / Ubuntu 24.04+ / RHEL 10)? | Veto on the PgDog track on our current distros |
| Vendor support contract required? | PgDog has an enterprise edition; HAProxy/PgBouncer have Percona/EDB-style support paths |

**Gate:** Phase 0 requirements sheet (RTO/RPO per data class, peak TPS, p99,
connection counts) signed off. These numbers become the R1 gates — never
"better than pgpool", which is a low bar.

### R1 — Build the default track beside pgpool, and harden it (1–2 weeks)

Deploy HAProxy + PgBouncer on all 3 nodes on new ports beside the running
pgpool. **TLS and the firewall allow-list are part of R1, not a later phase** —
fintech sign-off depends on them. Then run the chaos matrix **against this
track alone** (sequential runs; never two access layers under fault at once —
that confounds the results).

**Gate (targets from the R0 sheet, not baseline-relative):**
- hard-crash failover within the RTO target across **50 consecutive runs**
  (20 runs only bound the loss rate at ~14% at 95% confidence — not enough);
- zero lost acknowledged commits in every run (canary analyzer);
- zero split-brain samples (probe);
- a **24-hour soak** at 1.5× peak: stable checkpoints, no vacuum backlog,
  PgBouncer waiting clients ≈ 0, etcd fsync p99 < 10 ms;
- reads observed on all 3 nodes under load; stale-read count on 5001 within
  the per-class tolerance;
- connection capacity: measured peak + agreed headroom (not an arbitrary "10×").

### R1b — PgDog candidate track (only if R0 says it's relevant AND legal/platform clear)

Same harness, same gates, run after the default track's numbers are in — plus
PgDog-specific tests:

1. Kill a replica's TCP port → measure the ban time (a reported issue says a
   connection-refusing replica is not banned promptly; verify against the
   pinned version).
2. Hard-crash the primary → time until writes reach the new one.
3. Write-then-read loop, 10k iterations → count stale reads.
4. **Measure the real read distribution** — PgDog routes manual transactions
   (BEGIN…) to the primary, so ORMs that wrap everything in transactions may
   land most reads on the primary anyway. If the measured distribution matches
   the port-split default, the candidate's only advantage evaporates.
5. Kill PgDog on the VIP node; lose etcd quorum and watch the VIP (scenario 5).
6. Pin the exact version; rehearse an upgrade in the lab.

**Adopt PgDog only if it beats the default track on the same gates AND the
R0 checklist cleared.** Otherwise the default track proceeds.

### R2 — Shadow and cutover (1 week)

Mirror production traffic through the new layer (pgpool still primary).
Compare latency and error rates. Move one non-critical application, then the
rest. Rollback at every step = repointing the app or the VIP.

### R3 — Decommission pgpool (1 day)

Stop pgpool; delete its playbooks, scripts, watchdog/failover/reattach surface;
drop the `pgpool_pcp`/`pgpool_admin` superusers. The repo gets measurably
simpler — that is a feature, and the diff is the evidence.

### R4 — The "keep up" cadence (ongoing)

- **Scheduled full-deploy CI** (autobase's pattern): a nightly/weekly workflow
  that boots a 3-node lab, runs `site.yml`, and executes a scripted failover
  with the canary writer. The single highest-value CI upgrade.
- Quarterly landscape review (one page, committed): pooler ecosystem, Patroni/
  PostgreSQL minors, autobase direction — including whether PgDog reached 1.0,
  shed its platform floor, or changed licence terms.
- Quarterly restore drill + DR promotion drill (pgBackRest timers already
  schedule them; the drill is the telco plan §8 gate).

---

## 7. Audience deliverables

| Audience | What wins them | Where it comes from |
|---|---|---|
| **DevOps** | Explicit port contract, Prometheus on every layer, idempotent playbooks, CI that actually deploys, one-command TLS | §2 ports, R1 TLS, R4 CI, `09_Generate_TLS.yml` |
| **Telco** | RPO 0 for acknowledged commits, deterministic failover with evidence, transparent read scaling, capacity headroom | `synchronous_mode` + failsafe (on), 50-run gate + soak, multiplexing, canary/probe tooling |
| **Fintech** | TLS/mTLS everywhere, audit logging, PITR drills, single failover authority, no licence surprises | R1 hardening, pgBackRest drills, Patroni-only authority, **AGPL vetted in R0 before any spend** |

---

## 8. Verified fact base (every load-bearing claim, re-checked 2026-12-09)

| Claim | Source | Status |
|---|---|---|
| Patroni `GET /read-only` includes the primary | Patroni REST API docs (patroni.readthedocs.io) | ✓ verified |
| PgDog licence | GitHub API: `spdx_id: AGPL-3.0` | ✓ verified |
| PgDog platform floor: glibc 2.39+ (Debian 13, Ubuntu 24.04+, RHEL-family 10) | autobase README | ✓ verified — incompatible with our RHEL 9 / Debian 12 targets |
| PgDog status: "currently in beta testing, default in Autobase 3.0"; positioned for sharding | autobase README | ✓ verified — rev. 1's "autobase now ships PgDog" was overstated |
| `read_write_split` values: `exclude_primary` isolates the primary; `include_primary_if_replica_banned` exists; `"default"` is not a value | docs.pgdog.dev load-balancer page | ✓ verified — rev. 1's §4 config was wrong and is withdrawn |
| Manual transactions (BEGIN…) route to the primary | docs.pgdog.dev | ✓ verified — read distribution must be measured, not assumed |
| pgpool cap is raisable (`num_init_children`), the real gap is no transaction multiplexing | pgpool docs + audit H7 | ✓ correction adopted |
| vip-manager behaviour when etcd is unreachable | **unverified** | explicitly a chaos-scenario-5 test item, not a claim |
| PgDog replica-ban timing issues | reported issues, fix status unconfirmed | explicitly an R1b test item against the pinned version |

Rev. 1 errors withdrawn: PgDog-as-default framing; `read_write_split = "default"`/
`prefer_primary` config values; "autobase now ships PgDog" without the beta/
platform qualifiers; "10× ceiling" and "gap ≤ pgpool baseline" as gates;
TLS/firewall deferred to R4; simultaneous two-track chaos runs.
