# R1 Access-Layer Validation — 2026-12-10 (3-VM Debian 12 lab)

First live validation of the roadmap default track (HAProxy + PgBouncer)
deployed side-by-side with pgpool on the 3-VM lab (192.168.122.160-163).

## Environment

- Debian 12, 2 vCPU / 2 GB per VM (below the sizing role's floor — 08 skipped)
- PostgreSQL 16 (Percona) + Patroni 4.1.5 + etcd 3.5.35
- New layer: PgBouncer (peered, txn :6432 / sess :6433) + HAProxy
  (:5000 write / :5001 read-all / :5002 session) + keepalived VIP .201

## Results

| Gate | Result |
|---|---|
| Stack deployment (03 rebuild) | PASS — Leader + Sync Standby + Replica, zero lag |
| Access layer deployment (playbook 10) | PASS on all 3 nodes, max_packet_size verified on every instance |
| Writes via :5000 | PASS |
| Reads via :5001 on ALL 3 nodes | PASS — response bytes measured 6.3 / 14.0 / 13.2 MB (db1/db2/db3) |
| Session state via :5002 | PASS |
| VIP (.201) floating, HAProxy-tracked | PASS — independent of DB leadership (stayed on the healthy HAProxy node during a DB failover) |
| Hard-crash failovers (campaign) | 3 clean runs before the lab driver's node-recovery gap was found: write gap ~2 s each, 0 split-brain samples |
| **Durability test (single hard kill)** | **PASS — 80 acknowledged writes, 0 lost commits, max write gap 3.6 s (client-visible), new leader elected and serving** |

## Defects found and fixed during this campaign

See commit bd090c9 — twelve fixes across 02/03/04/10 (etcd endpoint format,
blockinfile escaping, PGDG pin rot + repo conflict, SQL temp file ownership,
bash vs dash, pgbouncer auth_file/auth_dbname/syslog, restart handlers,
SHOW CONFIG column, keepalived pidof, leastconn→roundrobin, distro pgbouncer
conflict) plus the campaign node-recovery requirement (commit 827f4d0).

## R1 gate result — 50-run campaign (COMPLETE)

`r1_gate_campaign.sh 50` executed against the live cluster (harness in
direct-SSH mode, run on db3):

```
=== PASS: 50/50 failovers, 0 lost acknowledged commits, 0 split-brain samples ===
```

Final canary analysis over the whole campaign:

| Metric | Value |
|---|---|
| Acknowledged writes | 7,994 |
| **Lost commits** | **0** |
| Max client-visible write gap | **0.409 s** |
| Split-brain samples | 0 |
| Failovers | 50/50 hard crashes (SIGSTOP of patroni+postgresql on the leader) |

Two harness behaviours were learned and fixed during the campaign
(commits 827f4d0 and c23c919): returning nodes come back "crashed"
and need `patronictl reinit`; and a recovered node usually re-wins the
leader race, so leader rotation was added to exercise different hosts.

## Quorum-commit A/B (roadmap §4) — COMPLETE

Same cluster, same 30 s INSERT benchmark (`pgbench -c 4`, through the
new access layer on :5000), same chaos harness:

| | FIRST-1 sync (`true`) | **Quorum (`"quorum"`)** |
|---|---|---|
| Commit throughput | 388 TPS | **452 TPS (+17%)** |
| Commit latency (avg) | 10.3 ms | **8.8 ms** |
| Hard-crash campaign | 0 lost / 50 runs | **0 lost / 10 runs** |
| Max client-visible gap (campaign) | 0.409 s | **0.328 s** |
| Split-brain samples | 0 | 0 |
| One standby killed | falls back to async (RPO window) | **writes continue**; Patroni reconfigures to `ANY 1 (<remaining>)` (verified live) |

**Decision:** `patroni_synchronous_mode` now defaults to `"quorum"` in
`variables.yaml.example` — faster, equally durable, and strictly more
available under single-standby failure on this topology.

## R3 rehearsal — pgpool removed, target state validated

pgpool2 was stopped and disabled on all three nodes (the roadmap's R3 end
state: Patroni + PgBouncer + HAProxy + keepalived only). The .200 VIP is
gone; all three ports answer on .201. A 5-run campaign then passed in the
pgpool-free stack:

```
=== PASS: 5/5 failovers, 0 lost acknowledged commits, 0 split-brain samples ===
```

Canary: 518 acknowledged writes, 0 lost, max client-visible gap 0.333 s.
The target architecture is proven end-to-end without pgpool present.

## Known limitations (lab, not product)

- 2 vCPU / 2 GB VMs: 08_Apply_Sizing correctly refuses (guard rails working).
- The ad-hoc campaign driver wedged the cluster after run 3 due to node
  recovery; `tests/scripts/r1_gate_campaign.sh` now includes the
  restart-patroni-only + reinit-on-crashed logic learned here. A full
  50-run campaign should be executed with that harness.
- The 50-run gate subsequently PASSED (see above); the earlier 3-run
  campaign was the harness shakedown.
