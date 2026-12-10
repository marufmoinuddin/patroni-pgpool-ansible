# ADR 0001 — Access layer is HAProxy + PgBouncer, not pgpool-II

- **Status:** Accepted (pgpool removed in roadmap R3, 2026-12-10)
- **Deciders:** repo owner, following the internal architecture review
- **Evidence:** [architecture-roadmap.md](../architecture-roadmap.md) §2–3,
  [solutions/patroni-pgpool-vs-haproxy-pgbouncer.md](../solutions/patroni-pgpool-vs-haproxy-pgbouncer.md),
  [operations/r1-access-layer-validation.md](../operations/r1-access-layer-validation.md),
  `tests/r3_decommission_selftest.yml`

## Context

The cluster needed an access layer giving clients one endpoint, connection pooling,
read routing, and a floating VIP. The original implementation used **pgpool-II**
(`playbooks/04_Configure_Pgpool.yml`, watchdog + PCP + VIP).

Constraints from the plan: 3 nodes only, telco-grade (low tolerance for stale reads
and lost commits), and connection counts that grow with application fan-out.

## Decision

Use **HAProxy + a peered PgBouncer fleet + keepalived**, and remove pgpool entirely.

- HAProxy implements a fixed port contract: `:5000` writes (checks Patroni
  `GET /primary`), `:5001` reads across all nodes (`GET /read-only`), `:5002`
  session-pinned traffic.
- PgBouncer runs as a `so_reuseport` fleet with a **transaction** pool (`:6432`) and a
  **session** pool (`:6433`), authenticating via `auth_query`.
- keepalived floats the VIP and tracks **HAProxy** health, not database leadership.

## Why pgpool was rejected

1. **Per-connection process model.** One child process per client connection caps
   vertical scale and makes pooling reuse partly a matter of luck; backend connections
   can reach `num_init_children × max_pool`.
2. **No transaction-level multiplexing**, which is the property that actually bounds
   server connections under application fan-out.
3. **Sizing distortion.** Reconciling PostgreSQL `max_connections` with pgpool's
   worst case inflated `max_connections` to 306 on every hardware profile and shrank
   `work_mem` (4/12/119 MB). Removing it made the CPU-derived budget match the plan's
   tables: 100/100/242 with `work_mem` 34/68/159 MB.
4. **Switchover detection.** pgpool needed an `on_role_change` callback plus
   `sr_check_period` tuning to close a ~4 min detection gap. HAProxy's
   `inter 1s fall 2` health checks replaced it with a measured **0.409 s** max
   client-visible write gap over 50 hard-crash failovers.

## Consequences

- **Positive:** bounded server connections, explicit port semantics, failover timing
  measured rather than inferred, and pgpool's configuration surface (watchdog, PCP,
  `pool_passwd`) is gone.
- **Negative / accepted:** a PgBouncer fleet is more moving parts than one daemon
  (peering required for cancel safety); and **rollback is now minutes, not seconds** —
  there is no second access layer to repoint to. The cutover rollback options are
  documented in [operations/r2-cutover.md](../operations/r2-cutover.md) §0.
- **Enforcement:** `tests/r3_decommission_selftest.yml` fails CI if pgpool is
  re-introduced (a re-added import or package *install*; purging a converted host
  remains allowed).

## Alternatives considered

| Option | Outcome |
|---|---|
| Keep pgpool-II | Rejected — above. |
| PgCat | Rejected — abandonment signal (open "abandoned since ~May 2025" issue) and CVE-2026-147434 with no fixed release. |
| PgDog | Candidate only — AGPL-3.0 licence verdict, pre-1.0 status and platform floor are unpaid entry conditions (roadmap R1b). |
