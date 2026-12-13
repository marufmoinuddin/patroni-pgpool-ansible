# Resilience & Self-Healing

> **Scope:** The resilience fixes in this repository so the cluster survives **single-host loss** without manual intervention, and *tells you* when it can't.

---

## DCS (etcd) Redundancy

| Topology | etcd failure tolerance | What you get |
|----------|------------------------|--------------|
| etcd co-located on 3 `pg_nodes` (default) | 1 etcd node | Losing any **2** DB hosts kills quorum → no leader (correct, but fragile) |
| **etcd on 3 dedicated witnesses** (`etcd_group: "etcd_nodes"`) | 1 etcd node, **plus** a DB host crash never touches quorum | DCS and DB failure domains are decoupled |
| etcd on **5 witnesses** | 2 etcd nodes | Tolerates two concurrent host losses end-to-end |

To use dedicated witnesses: add an `[etcd_nodes]` group (odd member count) to `hosts` and set `etcd_group: "etcd_nodes"` in `variables.yaml`. Playbook `02` targets that group; Patroni on `pg_nodes` then talks to **all** etcd endpoints (`etcd3.hosts`), so a local etcd failure never blinds Patroni.

## Fencing: softdog Watchdog (split-brain protection)

`playbooks/03_Configure_Patroni.yml` loads the kernel **softdog** module and configures Patroni's watchdog (`mode: automatic`, `/dev/watchdog`). If a primary is partitioned and loses DCS quorum, Patroni stops feeding the watchdog → the kernel **reboots the host** instead of letting a stale primary accept writes. Hardware watchdog `i6300ESB` is also supported for stronger guarantees. Disable with `patroni_watchdog: false` (e.g. on hardware with an external BMC).

## Boot Ordering & Restart Policy

- `etcd.service` now waits for `network-online.target`, never has its data directory wiped on re-runs, and uses `initial-cluster-state: existing` when member data already exists (fresh bootstrap still uses `new`).
- `patroni.service` has `Requires=etcd.service` (co-located mode), `After=network-online.target`, an `ExecStartPre` that **waits up to `etcd_wait_timeout` (90s) for a reachable etcd endpoint**, and `Restart=on-failure` with `StartLimitIntervalSec=0` — it never gives up.
- `pgpool.service` got `Restart=always` plus `network-online.target` ordering.
- **Data-dir guards:** playbooks `02`/`03` refuse to run when the etcd or PostgreSQL data directory sits on volatile storage (tmpfs/ramfs) — data must survive reboots.

> ⚠️ Re-running `site.yml` on a healthy cluster **no longer wipes etcd**. Only `etcd_force_reset: true` (fresh bootstrap / DR restore) wipes the DCS.

## pgpool Watchdog Hardening

- `heartbeat_port` (default `9694`) is now defined everywhere — it **must differ** from `wd_port` (`9000`) or watchdog heartbeats collide.
- Split-brain VIP protection comes from the watchdog quorum itself: a leader that loses quorum **resigns the delegate_ip** instead of serving the VIP alone. (`wd_quorum_exit` does not exist in pgpool-II 4.7 and is not set.)
- `wd_authkey` is configurable via `watchdog_authkey` (identical on all nodes).
- Duplicate config keys were removed from `pgpool.conf` (last-wins behaviour was a silent trap).

## Self-Healing (playbooks/06_Configure_Cluster_Health.yml)

| Timer | Interval | What it does |
|-------|----------|--------------|
| `patroni-self-heal.timer` | 30s | Restarts a **crashed/stopped/failed local** Patroni member. Never touches the leader. Remote crashed members are logged + alerted (manual `patronictl reinit pgcluster <member>` for corrupt data dirs) |
| `cluster-health.timer` | 60s | Checks etcd quorum, Patroni leader, pgpool watchdog quorum, backend status, VIP presence. Logs to `/var/log/patroni/cluster_health.log`, writes Prometheus textfile metrics for PMM, fires `health_alert_command` on CRITICAL |

Metrics exposed (scraped by PMM's node_exporter textfile collector):
`patroni_leader_present`, `patroni_leader{member=}`, `patroni_members_total`, `patroni_members_nonrunning`, `etcd_healthy`, `etcd_quorum`, `pgpool_wd_quorum`, `pgpool_backends_total/up`, `vip_present`.

Durable event log (Test 4 instrumentation): every leader election/change, leader-lost, DCS-leader-but-read-only false positive, writability-restored, and etcd quorum loss/restore is appended to `/var/log/patroni/leader_events.log` (ISO-8601 timestamps) and counted in monotonic Prometheus counters `patroni_leader_changes_total`, `patroni_leader_read_only_events_total`, `patroni_leader_lost_events_total`, `patroni_etcd_quorum_loss_total` — so a long soak produces a reviewable, queryable record of every transition instead of a flat log you have to grep.

Set `health_alert_command` (e.g. a webhook curl) in `variables.yaml` to get paged *before* an outage becomes permanent.

## Active Switchover Notification (playbooks/Optional_Configure_Switchover_Signal.yml)

Patroni's `on_role_change` callback (`files/pgpool_role_signal.sh`) eliminates the ~4-minute polling gap on clean switchover. The callback is **baked into `playbooks/03_Configure_Patroni.yml` for fresh installs**; the Optional playbook retrofits it onto an existing cluster.

1. **Trigger:** Patroni invokes callback on promotion to primary
2. **Authority check:** Confirms via `patronictl list -f json` that THIS node holds the DCS leader lease (etcd is the single source of truth — blocks old primary during any split-brain window)
3. **Mapping:** Maps local hostname/IP → pgpool backend node_id from `pgpool.conf`
4. **Notification:** Runs `pcp_promote_node` on ALL pgpool nodes (including the VIP-holding watchdog leader, since `pcp_listen_addresses='*'`)
5. **Pre-flight:** If pgpool marks this node down but backend is up, runs `pcp_attach_node` first (idempotent)

The callback only talks to pgpool; it never changes PostgreSQL. pgpool executes no failover command at all (see [pgpool.md](pgpool.md), "Who Decides What"). `sr_check_period` (derived from Patroni's `loop_wait`, 3 s on the LAN profile) bounds the residual window if the callback is missed. After a clean switchover a read replica can stay detached for up to `auto_failback_interval` (15 s) until pgpool's `auto_failback` re-attaches it (measured: about 11 s); writes are not affected. `auto_failback` only matches a standby to its Patroni member when `backend_application_nameN` equals the member name, which play 04 sets. It never re-attaches a primary, so a 5 s timer on each pgpool node re-attaches the confirmed Patroni Leader if Patroni restarted it in place.

## Measured on a Cluster

Lab run 2026-12-12: 3 DB nodes (4 vCPU, 4 GB), CentOS Stream 9, PostgreSQL 16, Patroni 4.1.5, pgpool-II 4.7.3, a canary writing 5 rows/s through the VIP and a split-brain probe on every node. Write gap is what a client sees through the VIP.

| Event | Write gap |
|-------|-----------|
| Clean switchover, idle or under pgbench | 3.4 - 4.2 s |
| `kill -9` of the primary's postgres (Patroni restarts it) | 5.8 s |
| Primary detached in pgpool while healthy | 12 s |
| Power-off of the primary VM | 26 - 28 s |
| Power-off of the node holding both the VIP and the primary | 22 - 28 s |
| Power-off of the node holding the VIP only | 22 - 29 s |
| Power-off of a standby, `synchronous_mode: quorum` | 2.5 s |
| Power-off of the sync standby, `synchronous_mode: true` | 26.5 s |

Lost acknowledged commits: 0 (6139 acknowledged in the final run). Split-brain samples: 0.

Three settings come from these runs, not from theory:

- **`synchronous_mode: quorum`** (the default). With plain `true`, losing the one sync standby stalls every write until Patroni picks another; with quorum any one of the two standbys is enough.
- **`tcp_keepalives_*` in the PostgreSQL parameters** (idle 30 s, interval 5 s, count 3). A pgpool node that loses power leaves half-open connections on every PostgreSQL node. With the OS default (2 hours) they used the connection slots and the new primary refused pgpool with "remaining connection slots are reserved".
- **`search_primary_node_timeout = 10`**. pgpool's main process handles no attach request while it searches for a primary, so a long search (60 s was measured) delays re-attaching the new primary by the same amount.

The 22 - 29 s after losing the VIP holder is pgpool's watchdog detection plus the VIP move. Shortening `wd_heartbeat_deadtime` did not help, so the defaults stay. Not measured: other PostgreSQL versions, Debian, TLS.

## Known Limitation: the VIP in a Watchdog Split

If the node holding the VIP stays alive but is cut off from its two peers (a switch or firewall fault, not a crash), the watchdog needs time to take the VIP away from it and give it to a node with quorum. Lab results on PostgreSQL 18 with TLS:

- Clients see no working endpoint for about 30 - 40 s (30.5 s and 39 s measured, in two runs).
- In one run both pgpool nodes held the VIP at the same sample (about +20 s); in the repeat, sampled every 3 s, one node held it at every sample. Treat a short overlap as possible.
- **Data stayed safe in both runs.** pgpool does not decide who is primary, Patroni does. Writes sent to the isolated pgpool were refused (`cannot execute INSERT in a read-only transaction`) for the whole cut and never reached a demoted node; no row was lost or duplicated and there were no split-brain samples. The isolated node's own monitor reports `etcd quorum lost`, `no Patroni leader` and `pgpool watchdog quorum lost` (`cluster-health.timer`), which is the page.

What to do about it: applications must reconnect and retry (they will see connection errors and read-only errors for tens of seconds), and a central monitor should alert on `sum(vip_present) > 1` over the nodes' textfile metrics held for more than a minute. Shortening `wd_heartbeat_deadtime` did not shorten the move in a lab test (22 - 29 s either way), so the watchdog defaults stay.

## pgpool Timeouts Are in Milliseconds

`connect_timeout` is in milliseconds (pgpool default 10000). It was once set to 10, meaning 10 ms: a lab test that added 30 ms of latency to one healthy standby made pgpool mark it down within 10 s. At the current value of 1000 the same test (30 ms and 200 ms) left all three backends `up`, and powering off the primary still gave a 25 s write gap. Keep `connect_timeout` well above the worst plausible round trip, and below `health_check_timeout`.

## What About "All Hosts Down"?

No HA topology survives every node dying at once — that is disaster recovery, not high availability. Documented restore path: bring etcd up first (members with `initial-cluster-state: existing`), then Patroni on one node, then the rest — or restore from pgBackRest if data is unrecoverable. The fixes above buy you: **losing any single host** (or two, with 5-node etcd) with **no total outage**.

## Named Architectural Finding: DCS is a Single Point of Failure for Write Availability

> **Finding (confirmed by Test 3 — mixed/cascading failure, 2026-08-11):**
> **etcd is a single point of failure for *write availability* in this architecture.** During Test 3, two of three PostgreSQL nodes were fully healthy throughout, and yet **all writes stopped completely** because the etcd cluster lost quorum (one member killed + 30% packet loss between the two survivors made a 2-of-3 quorum unreachable). The cluster correctly chose **safe-unavailable** (zero primaries, read-only, no split-brain, no data loss — 53/53 confirmed writes survived), but the outcome stands: a healthy database cannot accept writes without a healthy DCS.
>
> **Implication:** DCS availability is the upper bound on write availability. Any failure that degrades etcd quorum — even while every Postgres node is healthy — takes the entire cluster read-only.
>
> **Proposed mitigation (cross-ref DCS Redundancy above):** decouple the DCS failure domain from the database failure domain so a DB-host problem cannot take quorum down with it. Concrete options, in increasing order of cost:
> 1. **Dedicated etcd witness nodes** (`etcd_group: "etcd_nodes"`) — etcd no longer co-locates with Postgres, so a DB host crash never touches quorum.
> 2. **5-node etcd topology** — tolerates two concurrent etcd losses, end-to-end, instead of one.
> 3. Combination of the above (dedicated witnesses *and* 5 members) for the strongest separation.
>
> This is an architectural recommendation for a follow-up decision — **not a blocker** for the current single-host-loss HA guarantees, which are unaffected.

---

## Further Reading

- [Operations Guide](../operations/operations.md) — health timers and event logs