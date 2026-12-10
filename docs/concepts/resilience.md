# Resilience & Self-Healing

> **Scope:** The resilience fixes in this repository so the cluster survives **single-host loss** without manual intervention, and *tells you* when it can't.

---

## DCS (etcd) Redundancy

| Topology | etcd failure tolerance | What you get |
|----------|------------------------|--------------|
| etcd co-located on 3 `pg_nodes` (default) | 1 etcd node | Losing any **2** DB hosts kills quorum → no leader (correct, but fragile) |
| **etcd on 3 dedicated witnesses** (`etcd_group: "etcd_nodes"`) | 1 etcd node, **plus** a DB host crash never touches quorum | DCS and DB failure domains are decoupled |
| etcd on **5 witnesses** | 2 etcd nodes | Tolerates two concurrent host losses end-to-end |

To use dedicated witnesses: add an `[etcd_nodes]` group (odd member count) to `hosts.ini` and set `etcd_group: "etcd_nodes"` in `variables.yaml`. Playbook `02` targets that group; Patroni on `pg_nodes` then talks to **all** etcd endpoints (`etcd3.hosts`), so a local etcd failure never blinds Patroni.

## Fencing: softdog Watchdog (split-brain protection)

`playbooks/03_Configure_Patroni.yml` loads the kernel **softdog** module and configures Patroni's watchdog (`mode: automatic`, `/dev/watchdog`). If a primary is partitioned and loses DCS quorum, Patroni stops feeding the watchdog → the kernel **reboots the host** instead of letting a stale primary accept writes. Hardware watchdog `i6300ESB` is also supported for stronger guarantees. Disable with `patroni_watchdog: false` (e.g. on hardware with an external BMC).

## Boot Ordering & Restart Policy

- `etcd.service` now waits for `network-online.target`, never has its data directory wiped on re-runs, and uses `initial-cluster-state: existing` when member data already exists (fresh bootstrap still uses `new`).
- `patroni.service` has `Requires=etcd.service` (co-located mode), `After=network-online.target`, an `ExecStartPre` that **waits up to `etcd_wait_timeout` (90s) for a reachable etcd endpoint**, and `Restart=on-failure` with `StartLimitIntervalSec=0` — it never gives up.
- The access-layer units (`haproxy`, `keepalived`, `pgbouncer@txn-1`,
  `pgbouncer@sess-1`) are enabled at boot and restarted by systemd; playbook 10
  hardens them with `MemoryMax`/`MemoryHigh`, `NoNewPrivileges` and non-root
  execution so a pooler crash cannot take the host with it.
- **Data-dir guards:** playbooks `02`/`03` refuse to run when the etcd or PostgreSQL data directory sits on volatile storage (tmpfs/ramfs) — data must survive reboots.

> ⚠️ Re-running `site.yml` on a healthy cluster **no longer wipes etcd**. Only `etcd_force_reset: true` (fresh bootstrap / DR restore) wipes the DCS.

## Access-Layer Hardening (replaces the pgpool watchdog)

R3 removed the pgpool watchdog, so the quorum/heartbeat tuning it needed
(`heartbeat_port` vs `wd_port`, `wd_authkey`) is gone with it. What replaced it:

- **VIP follows HAProxy, not the DB.** keepalived runs a `vrrp_script` that
  checks HAProxy is alive; a DB failover does not move client traffic, and a
  hung HAProxy *is* detected (roadmap §6.3).
- **Fail-fast on role change.** HAProxy uses `inter 1s fall 2 rise 2` with
  `on-marked-down shutdown-sessions`, so a demoted primary stops receiving
  writes and its established connections are closed rather than left to hang.
- **Blast-radius control.** `MemoryMax`/`MemoryHigh` on the pooler units mean an
  OOM-killed PgBouncer drops that node's connections and restarts; the database
  host survives (roadmap §3.2 layer 3).
- **Early input limits.** `max_packet_size` capped at 256 MB, plus
  `client_login_timeout` and `query_wait_timeout`, so oversized input is
  rejected before it can exhaust memory.

## Self-Healing (playbooks/06_Configure_Cluster_Health.yml)

| Timer | Interval | What it does |
|-------|----------|--------------|
| `patroni-self-heal.timer` | 30s | Restarts a **crashed/stopped/failed local** Patroni member. Never touches the leader. Remote crashed members are logged + alerted (manual `patronictl reinit maruf <member>` for corrupt data dirs) |
| `cluster-health.timer` | 60s | Checks etcd quorum, Patroni leader, **access-layer units and the 5000/5001/5002/6432/6433 port contract**, VIP presence. Logs to `/var/log/patroni/cluster_health.log`, writes Prometheus textfile metrics for PMM, fires `health_alert_command` on CRITICAL |

Metrics exposed (scraped by PMM's node_exporter textfile collector):
`patroni_leader_present`, `patroni_leader{member=}`, `patroni_members_total`, `patroni_members_nonrunning`, `etcd_healthy`, `etcd_quorum`, `access_layer_ports_listening`, `access_layer_ports_expected`, `access_layer_services_down`, `vip_present`. (The `pgpool_*` metrics were removed with R3.)

Durable event log (Test 4 instrumentation): every leader election/change, leader-lost, DCS-leader-but-read-only false positive, writability-restored, and etcd quorum loss/restore is appended to `/var/log/patroni/leader_events.log` (ISO-8601 timestamps) and counted in monotonic Prometheus counters `patroni_leader_changes_total`, `patroni_leader_read_only_events_total`, `patroni_leader_lost_events_total`, `patroni_etcd_quorum_loss_total` — so a long soak produces a reviewable, queryable record of every transition instead of a flat log you have to grep.

Set `health_alert_command` (e.g. a webhook curl) in `variables.yaml` to get paged *before* an outage becomes permanent.

## Switchover Detection (was: the pgpool callback)

R3 deleted `files/pgpool_role_signal.sh`, its `on_role_change` callback and
`playbooks/Optional_Configure_Switchover_Signal.yml` — all three existed only
to close a ~4 min gap in telling *pgpool* about a clean switchover.

That gap no longer exists because nothing polls for role changes any more.
HAProxy asks each backend directly, every second:

```
option httpchk GET /primary          # on the Patroni REST API, :8008
default-server inter 1s fall 2 rise 2 on-marked-down shutdown-sessions
```

Measured in R1: **0.409 s** worst-case client-visible write gap across 50
hard-crash failovers, zero lost acknowledged commits — versus the ~4 min the
callback used to fix. The callback is the worse tool for the job it was solving.
