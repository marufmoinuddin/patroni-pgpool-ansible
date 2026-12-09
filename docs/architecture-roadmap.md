# Architecture Roadmap — the next generation of this cluster

**Date:** 2026-12-09 · **Status:** proposed · **Supersedes:** the access-layer half of
[telco-grade-improvement-plan.md](telco-grade-improvement-plan.md) §5 (Phase 3 decision)

This plan turns everything we learned in 2026-12 (the production audit, the
autobase comparison, the pooler landscape review) into one decision and a
phased path to it.

---

## 1. Executive summary

**Decision: replace pgpool-II with PgDog as the access layer, with
HAProxy + PgBouncer as the pre-validated fallback.**

PgDog is the only single component that satisfies all three hard
constraints at once:

| Hard constraint | PgDog | HAProxy + PgBouncer | pgpool-II (today) |
|---|---|---|---|
| 3-node friendly (co-located, no extra machines) | ✓ | ✓ | ✓ |
| HA + failover (Patroni stays the sole authority) | ✓ health checks follow Patroni promotions | ✓ REST checks + `shutdown-sessions` | ✗ watchdog = a second quorum system |
| **Reads served by all 3 nodes** | ✓ **primary included in the read pool by default** | ✓ via Patroni's `/read-only` endpoint | ✓ (its one genuine strength) |
| Connection capacity (multiplexing) | ✓ transaction pooling | ✓ transaction pooling | ✗ one forked child per client session |
| Transparent read/write split (no app changes) | ✓ native SQL parser, CTE-write aware | ✗ split by port — apps use two endpoints | ✓ but with misclassification risk |
| Operational surface | one TOML config, live reload, Prometheus | three configs (LB + pooler + auth_query) | watchdog, delegate_ip, failover scripts, sr_check |

Verified facts behind the table:

- Patroni exposes `GET /read-only` — "like `/replica`, but also includes the
  primary" (Patroni REST API docs). This is what makes the fallback track
  read from all 3 nodes.
- PgDog: "By default, if replica databases are configured, the primary is
  treated as one of them when serving read queries" and it "recursively
  checks CTEs and, if any of them contains a query that could trigger a
  write, it will send the whole statement to the primary" (docs.pgdog.dev).
- PgDog is the successor of PgCat by the same author, and it is the pooler
  autobase (4.4k stars, the upstream heavyweight) now ships — the clearest
  "direction of travel" signal in this ecosystem.
- The independent pooler comparison (upsystems.net, Oct 2026) and our own
  audit converge on the same weakness in our current stack: pgpool's
  per-child session reuse caps concurrent connections architecturally
  (audit H7) — no amount of tuning removes the ceiling.

**Why not just HAProxy + PgBouncer (the "boring" default)?** It remains the
most proven stack and stays fully specified as the fallback — but it splits
reads and writes **by port**, which means every application changes its
connection topology. Telco and fintech estates are full of legacy apps
where that is a project of its own. PgDog gives the same multiplexing with
zero application changes. The risk of PgDog's youth is handled by hard
adoption gates (§6), not by ignoring the better architecture.

**What does NOT change:** the Patroni + etcd foundation (the audit's own
verdict: the strongest part of this repo), pgBackRest with scheduled
backups and repo2, the auto-tuning algorithm, the canary/split-brain test
tooling, TLS, and the health monitor. Only the access plane moves.

---

## 2. Audiences and what "likable" means for each

| Audience | What wins them | How this plan delivers |
|---|---|---|
| **DevOps** | One-command deploys, idempotency, CI, Prometheus, small mental model, no snowflake scripts | One TOML-configured component replaces watchdog + failover scripts + sr_check + reattach timers; live config reload; `/metrics` on every layer; the existing CI plus a scheduled full-deploy job (§6 R5) |
| **Telco** | RPO 0 for acknowledged commits, deterministic failover, transparent read scaling, capacity headroom, evidence | `synchronous_mode` + `failsafe_mode` already on; reads from all 3 nodes with **no application changes**; transaction multiplexing removes the 64-session ceiling; every claim gated by the canary writer + split-brain probe + chaos matrix |
| **Fintech** | Compliance story: TLS/mTLS everywhere, audit logging, PITR drills, no split-brain, secrets discipline | `09_Generate_TLS.yml` + `etcd_tls`/`patroni_restapi_tls` machinery already built; single failover authority (Patroni) — no second consensus system to audit; quarterly restore drills scheduled (§6 R5) |

---

## 3. Target architecture (strictly 3 nodes)

```
                          ┌──────────────────────────────┐
                          │  VIP 192.168.122.200          │
                          │  (vip-manager: watches the    │
                          │   Patroni leader key in etcd  │
                          │   — ONE consensus authority) │
                          └──────────────┬───────────────┘
                                         │
        ┌────────────────────────────────┼────────────────────────────────┐
        │ db1 (primary)                  │ db2 (sync standby)             │ db3 (replica)
        │ ┌───────────────────────────┐  │ ┌───────────────────────────┐  │
        │ │ PgDog :6432               │  │ │ PgDog :6432               │  │  (on every node)
        │ │  • transaction pooling    │  │ │  • health checks:         │  │
        │ │  • SQL-aware R/W split    │  │ │    follows Patroni roles  │  │
        │ │  • reads → all 3 nodes    │  │ │  • reads → all 3 nodes    │  │
        │ │  • writes → primary       │  │ │  • writes → primary       │  │
        │ └──────────┬────────────────┘  │ └───────────────────────────┘  │
        │            │ local socket       │                                │
        │ ┌──────────▼────────────────┐  │ ┌───────────────────────────┐  │
        │ │ PostgreSQL 16 + Patroni   │◄─┼─┤ streaming replication      │  │
        │ └──────────┬────────────────┘  │ └───────────────────────────┘  │
        │            │                   │                                │
        │ ┌──────────▼────────────────┐  │ ┌───────────────────────────┐  │
        │ │ etcd (co-located, TLS)    │◄─┼─┤ etcd                        │  │
        │ └───────────────────────────┘  │ └───────────────────────────┘  │
        └────────────────────────────────┴────────────────────────────────┘
                                         │
                          pgBackRest repo host + S3 repo2 (offsite)
                          Prometheus scrapes: node, postgres, patroni /metrics,
                          pgdog /metrics, pgbackrest exporter
```

### Component roles

- **Patroni** — the ONLY promotion authority (unchanged). Sync mode with 1
  synchronous standby, failsafe mode, softdog fencing, `primary_start_timeout: 60`.
- **PgDog** (new) — pooling + routing only. It never promotes anything: its
  health checks watch PostgreSQL roles and follow Patroni's decisions.
  Reads are balanced across primary + both replicas by default
  (`read_write_split` can later isolate the primary if write-heavy telco
  ingest demands it). One connection string per app; no ports to choose.
- **vip-manager** (new) — floats the VIP by watching the Patroni leader key
  in etcd: the same key Patroni uses. No second quorum protocol (this is
  the audit's Option C). ~1 s reaction. Alternatives, decided by Phase R0
  testing: keepalived tracking PgDog health (VIP independent of DB
  leadership), or multi-host connection strings
  (`target_session_attrs=read-write`) for cloud-native apps that need no VIP.
- **etcd** — stays co-located for the strict 3-node constraint, with
  `failsafe_mode` already covering the co-location risk. The witness-group
  upgrade (`[etcd_nodes]`, already supported by the playbooks) remains the
  documented next step the day a 4th machine is allowed.
- **PgBouncer** — not deployed in the PgDog track. Its sizing formulas
  (`sz_pgb_*` in `group_vars/all/sizing.yml`) are already implemented and
  become the fallback track's configuration.

### Failover sequence (hard crash of the primary)

1. Patroni leader key expires (ttl 20) → sync standby promotes (~15–25 s,
   measured by the canary writer).
2. vip-manager sees the new leader key → moves the VIP (~1 s).
3. PgDog health checks see the new primary role → writes route there;
   the dead node is pulled from the read pool automatically.
4. The old primary rejoins via pg_rewind; PgDog re-adds it to the read pool.

No failover scripts, no watchdog quorum, no reattach timers. Every step is
observable in Prometheus and provable with the canary + split-brain probe.

---

## 4. Sizing: the algorithm extends, nothing is thrown away

The auto-tuning system already computes the PgBouncer fallback values
(`sz_pgb_instances`, `sz_pgb_default_pool_size`, guard rails). The PgDog
track adds one block to `group_vars/all/sizing.yml`:

```
sz_pgdog_max_client_conn   = pg_max_client_conn (workload input, default 5000)
sz_pgdog_pool_size         = sz_conn_budget_cpu          (3 × cores server conns)
sz_pgdog_pool_timeout      = 60s
sz_pgdog_read_write_split  = "default"   (primary in read pool; "prefer_primary"
                                          isolates the primary for write-heavy ingest)
```

The reconciliation logic flips from pgpool's `num_init_children × max_pool`
demand to the pool budget — the same guard-rail asserts apply (pools must
fit `max_connections − 30`, memory ≤ 80% RAM). The sizing self-test gains a
fourth profile asserting the PgDog values.

---

## 5. Migration plan (phased, gated — nothing moves without evidence)

### R0 — Baseline and lab (1 week)

Run the existing tooling under real load: `tests/scripts/canary_writer.sh`,
`canary_analyze.sh`, `splitbrain_probe.sh`, the fault-injection harness.
Record TPS, p99, failover duration, client-visible write gap, and the
**peak concurrent client connections** — the number that decides whether
the pgpool ceiling is even binding for you.

**Gate:** baseline numbers recorded. If peak connections fit comfortably
inside the tuned pgpool ceiling AND read scaling is adequate, the access
layer is not your problem — stop here and revisit quarterly.

### R1 — PgDog spike, side-by-side (1–2 weeks)

Deploy PgDog on all 3 nodes on **new ports** (e.g. 6433) beside the running
pgpool. Point the canary writer and workload scripts at it. Run the full
chaos matrix from the telco plan §10 against BOTH access layers
simultaneously.

**Gate (all must pass on PgDog):**
- zero lost acknowledged commits in 20 hard-crash runs (canary analyzer);
- zero split-brain samples (probe);
- failover write gap ≤ the pgpool baseline;
- reads observed on all 3 nodes under load (per-node query counters);
- no stale-read violations beyond `delay_threshold` equivalent.

**If any gate fails and cannot be fixed within the spike:** switch to the
fallback track — HAProxy (5000 write / 5001 read via `/read-only` / 5002
session-mode) + PgBouncer, whose full configs already exist in
[telco-grade-improvement-plan.md](telco-grade-improvement-plan.md) §5 and
whose sizing formulas are already implemented. The fallback is not a
consolation prize; it is the pattern the audit, the plan, and the
independent pooler review all recommend as the boring default.

### R2 — Shadow and cutover (1 week)

Mirror production traffic through PgDog (pgpool still primary). Compare
latency and error rates. Move one non-critical application, then the rest.
Rollback at every step = repointing the app (or the VIP) back to pgpool.

### R3 — Decommission pgpool (1 day)

Stop pgpool, remove its playbooks/scripts/roles (`pgpool_pcp`, `pgpool_admin`
superusers dropped), delete the watchdog/failover/reattach surface. The
repo gets visibly simpler — that is a feature.

### R4 — Hardening pass on the new layer

TLS client-side on PgDog, `read_write_split` tuning per workload class,
per-app pool overrides, updated firewall allow-list (6432 replaces 9999;
drop 9000/9694 watchdog ports), runbooks rewritten.

### R5 — The "keep up" cadence (ongoing)

- **Scheduled full-deploy CI** (steal autobase's pattern): a nightly/weekly
  workflow that boots a 3-node lab (containers or libvirt), runs
  `site.yml`, and executes a scripted failover with the canary writer.
  This is the single highest-value CI upgrade and the honest answer to
  "can this repo be trusted".
- Quarterly landscape review: pooler ecosystem (PgDog releases), Patroni/
  PostgreSQL minors, autobase's direction — one page, committed.
- Quarterly restore drill + DR promotion drill (already scheduled by the
  pgBackRest timers; the drill itself is the telco plan §8 gate).

---

## 6. Risks and mitigations

| Risk | Mitigation |
|---|---|
| PgDog is young — fewer 3 a.m. battle stories | Hard adoption gates (R1); HAProxy+PgBouncer fallback fully specified and sized; PgDog's lineage (PgCat author + autobase adoption) de-risks the trajectory, not the version |
| VIP coupled to DB leader (vip-manager) while PgDog on that node is unhealthy | HAProxy-style `Restart=always` + health-monitor alert; keepalived alternative documented; decision made on R0/R1 evidence, not taste |
| Transaction pooling breaks session-state apps (SET, advisory locks, LISTEN) | PgDog session mode per pool for the apps that need it (same two-pool pattern the telco plan §5 prescribes); canary writer catches violations during R1 |
| Read-your-writes on replicas after failover | Sync standby is the promotion candidate (already `synchronous_mode`); PgDog routes writes to the new primary within its health-check interval — measured, not assumed, in R1 |
| Strict 3 nodes keeps etcd co-located (one host loss = DB member + etcd member) | `failsafe_mode` (on) + quorum survives single loss; witness-group upgrade documented and playbook-supported for the day a 4th machine appears |

---

## 7. Success criteria

1. Peak concurrent connections ≥ 10× the pgpool ceiling, measured, with p99
   flat (multiplexing working).
2. Reads demonstrably served by all 3 nodes under load, with the primary
   included by default.
3. Hard-crash failover: zero lost acknowledged commits, zero split-brain
   samples, write gap ≤ baseline — canary-proven, not claimed.
4. One connection string per application; zero application changes in the
   PgDog track.
5. The repo's pgpool-specific surface (watchdog, failover scripts, sr_check,
   reattach timers, PCP) deleted — measurably smaller operational surface.
6. Scheduled CI that deploys the whole stack and fails it over, green.
