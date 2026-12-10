# Domain glossary

> **For agents.** Every term below is used in this repo's code, config, or tests.
> Definitions are the ones this project actually relies on — not textbook variants.

## Cluster & data plane

| Term | Meaning here |
|---|---|
| **Patroni** | Cluster manager. Elects the primary via the DCS, drives failover, bootstraps replicas, pushes PostgreSQL parameters cluster-wide. Exposes a REST API on `:8008`. Does **not** route client traffic. |
| **etcd** | Distributed consensus store (Raft). Holds the leader lock and cluster config. 3 nodes tolerant of 1 loss; quorum is 2/3. Called **the DCS** in Patroni's terminology. |
| **DCS** | "Distributed Configuration Store" — the etcd cluster, and by extension the key namespace `/<namespace>/<scope>/…`. Patroni's source of truth. |
| **Leader lock** | The etcd key only one Patroni member may hold. Holding it is what makes a node primary. Losing etcd quorum ⇒ no leader ⇒ no writes. |
| **Timeline** | PostgreSQL's WAL branch counter. A new timeline begins at each promotion; it is how a promoted node proves it superseded the old primary. |
| **WAL** | Write-ahead log. Replicated to standbys; archived by pgBackRest for PITR. Monitored as `pg_wal` size (a growing `pg_wal` means replication or archiving is stuck). |
| **LSN** | Log Sequence Number — byte offset in the WAL. Used to express replication position and measured lag. |
| **primary / replica / standby** | The write-accepting node / a streaming follower. Patroni reports roles as `Leader` and (with quorum commit) `Quorum Standby`. |
| **split-brain** | Two nodes simultaneously accepting writes. Prevented by the leader lock + self-fencing (watchdog). Every failover campaign asserts **0 split-brain samples**. |
| **fencing / watchdog** | If a member loses DCS quorum it stops feeding the kernel watchdog, which reboots the host — so a stale primary cannot keep accepting writes. Configured in playbook 03 (`softdog`). |
| **failsafe_mode** | During a DCS outage, Patroni keeps a primary running **only if all replicas acknowledge it**; helps for etcd-only faults (process crash, slow disk), not node loss. |

## Durability & measurement

| Term | Meaning here |
|---|---|
| **RPO** | Recovery Point Objective — how much committed data may be lost. This repo claims *"zero acknowledged-commit loss under any single failure, with strict or quorum commit"* — never unconditional "RPO 0". |
| **RTO** | Recovery Time Objective — how long clients are down. Measured as the **client-visible write gap** during failover. |
| **synchronous_mode: true (FIRST-1)** | Commit is acknowledged by the first synchronous standby; falls back to async if none exists (⇒ an RPO window). |
| **synchronous_mode: quorum** | `ANY N` voters acknowledge. Property relied on: any quorum-capable subset includes a node with the latest commit. **This repo's default** — measured to beat FIRST-1 on the latency tail. |
| **synchronous_mode_strict** | Blocks writes when no sync standby exists. Trades write availability for durability. |
| **acknowledged commit** | A commit the client was told succeeded. The canary logs these; losing one is the failure the gates detect. |
| **canary** | A tiny writer (`tests/scripts/canary_writer.sh`) inserting rows continuously, logging every acknowledged commit with a timestamp. Comparing its log to the table reveals lost commits and the write gap. |
| **gate** | A pass/fail measurement with a threshold (e.g. "etcd fsync p99 < 10 ms", "50/50 failovers, 0 lost commits"). Gates live in the roadmap and the R1 runbook. |
| **split-brain probe** | `tests/scripts/splitbrain_probe.sh` — connects directly to each DB node once a second, flagging any moment with more than one writable node. |

## Access plane

| Term | Meaning here |
|---|---|
| **VIP** | Virtual IP clients connect to (`haproxy_vip_address`, default `.201`). Floated by keepalived. |
| **keepalived / VRRP** | Floats the VIP between nodes using the VRRP protocol. **Tracks HAProxy health, not database leadership** — deliberately. |
| **HAProxy** | TCP load balancer implementing the port contract; health-checks each node's Patroni REST API. `inter 1s fall 2` ≈ 2 s to notice a role change. |
| **Port contract** | The fixed client-facing ports: **`:5000` writes**, **`:5001` reads (all nodes)**, **`:5002` session-pinned**. CI asserts these cannot move. |
| **PgBouncer** | Connection pooler multiplexing many clients onto a bounded server pool. One process uses one core, hence a **fleet**. |
| **pool_mode: transaction** | Server connection released at transaction end — high reuse, but no session state. Used on `:6432`. |
| **pool_mode: session** | Server connection held for the client session — needed for `SET`, temp tables, advisory locks. Used on `:6433`. |
| **auth_query** | PgBouncer asks PostgreSQL for the client's password hash (`pgbouncer.get_auth()`) instead of keeping a plaintext `pool_passwd`. |
| **peering / `so_reuseport`** | Multiple PgBouncer processes share one port; peering (`[peers]`, needs ≥1.19) forwards cancel requests to the process that owns the query. |
| **`max_packet_size`** | Hard cap on a single protocol packet (query or result row). Shipped at 256 MB, far below the 2 GB default, as an overload control. |

## Repository process terms

| Term | Meaning here |
|---|---|
| **R0–R4** | Phases of [architecture-roadmap.md](architecture-roadmap.md): R0 baseline, R1 build the access layer, R1b PgDog candidate, R2 cutover, R3 decommission pgpool (**done**), R4 keep-up cadence. |
| **R3 invariants** | `tests/r3_decommission_selftest.yml` — fails CI if pgpool is re-introduced (install yes/no, import, config, sizing vars). |
| **pgpool-II** | The *retired* access layer (per-connection process model, no transaction multiplexing). Removed in R3; do not re-introduce. |
| **PgDog / PgCat** | Evaluated alternative poolers. PgCat **rejected** (abandonment + CVE); PgDog is a **candidate** with conditions (AGPL licence, pre-1.0, platform floor). |
| **`fresh_install`** | The only flag that authorises destructive cleanup. Default `false`; playbook 03 refuses to re-run without it. |
| **sizing** | The computed tuning path: hardware facts → `roles/pg_sizing` → DCS parameters + kernel settings. Never hand-tuned. |
| **shared_buffers / work_mem / maintenance_work_mem** | PostgreSQL memory knobs derived by the sizing role from RAM and the connection budget. |
| **hugepages** | Pre-allocated 2 MB pages for `shared_buffers`; count computed by the sizing role, applied via `/etc/sysctl.d/90-postgres.conf`. |
| **PITR** | Point-in-time recovery, provided by pgBackRest (with a **stanza** per cluster). |
