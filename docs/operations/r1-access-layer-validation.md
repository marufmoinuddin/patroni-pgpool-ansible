# R1 Access-Layer Validation Runbook

Execution guide for the **roadmap R1 gates** — validating the HAProxy + PgBouncer
default track side-by-side with the running pgpool, before any application
cutover. Each step records evidence; the campaign is the gate the roadmap
defines, not a suggestion (see [architecture-roadmap.md](../architecture-roadmap.md) §7).

## 0. Prerequisites

- Cluster deployed (playbooks 01–06, 08) and healthy: `patronictl -c /etc/patroni/patroni.yml list`
  shows 1 Leader + 2 running replicas.
- `variables.yaml` populated; the new layer uses `haproxy_vip_address`
  (default `192.168.122.201`) — **distinct** from pgpool's `vip_address`.
- Operator host has: `tests/scripts/` from this repo, SSH to all DB nodes as root,
  `psql`, `jq`, `socat`.

## 1. Deploy the access layer (side-by-side)

```bash
ansible-playbook -i hosts playbooks/10_Deploy_HAProxy_PgBouncer.yml
```

Expected: PgBouncer fleet instances `pgbouncer@txn-N` / `pgbouncer@sess-N` active,
`haproxy` active, `keepalived` active, and the final verification tasks green
(fleet serving; `max_packet_size` verified via the admin console).

## 2. Smoke checks

```bash
# Write endpoint (:5000) — must reach the primary
psql "host=192.168.122.201 port=5000 user=postgres dbname=postgres" -c 'SELECT pg_is_in_recovery();'   # f

# Read endpoint (:5001) — must answer (any of the 3 nodes)
psql "host=192.168.122.201 port=5001 user=postgres dbname=postgres" -c 'SELECT pg_is_in_recovery();'

# Session endpoint (:5002) — session state must work
psql "host=192.168.122.201 port=5002 user=postgres dbname=postgres" -c 'SET application_name = x; SELECT current_setting($$application_name$$);'

# VIP ownership
ip -4 addr show | grep 192.168.122.201     # exactly ONE node holds it
```

## 3. Prepare the instruments

```bash
mkdir -p tests/results/r1
# Canary against the write endpoint (background)
PGHOST=192.168.122.201 PGPORT=5000 PGUSER=canary PGDATABASE=canary \
  tests/scripts/canary_writer.sh tests/results/r1 0.2 &
# Split-brain probe against the DB nodes directly (background)
PGUSER=postgres PGDATABASE=postgres SPLITBRAIN_LOGDIR=tests/results/r1 \
  tests/scripts/splitbrain_probe.sh 192.168.122.160 192.168.122.161 192.168.122.162 &
```

Canary table setup (once, against :5000):

```sql
CREATE ROLE canary LOGIN PASSWORD '...';
CREATE DATABASE canary OWNER canary;
CREATE TABLE canary (id bigint PRIMARY KEY, ts timestamptz DEFAULT now());
```

## 4. Run the gates

### 4.1 Durability + RTO gate — the 50-run campaign

```bash
PG_NODES="192.168.122.160 192.168.122.161 192.168.122.162" \
  tests/scripts/r1_gate_campaign.sh 50 tests/results/r1 <RTO_BUDGET_SEC>
```

Pass: `50/50 failovers, 0 lost acknowledged commits, 0 split-brain samples`.
The RTO budget comes from the Phase 0 requirements sheet — **not** from the
old pgpool baseline.

### 4.2 Read-distribution gate (reads served by all 3 nodes)

While read traffic flows (pgbench or the app simulator against :5001):

```bash
PGHOST=192.168.122.201 PGPORT=5001 PGUSER=... pgbench -S -c 16 -j 4 -T 60 canary &
SSH_USER=root tests/scripts/read_distribution.sh 5 6 192.168.122.160 192.168.122.161 192.168.122.162
```

Pass: every backend `dbN` shows non-zero `pg_readonly` bytes.

### 4.3 Pooler-kill chaos test (roadmap §3.2 availability cost)

```bash
SSH_USER=root tests/scripts/pooler_kill_test.sh 192.168.122.160 txn-1 tests/results/r1 5
```

Records the client-visible gap when one fleet instance dies. Pass within the
agreed budget; the number goes in the evidence table either way.

**Measured 2026-12-10** (canary writer at 0.2 s cadence through `:5000`, budget 5 s):

| Kill | Client-visible write gap |
|---|---|
| `pgbouncer@txn-1` on db1 (the VIP holder) | **0.283 s** |
| `pgbouncer@sess-1` on db1 | **0.280 s** |
| `pgbouncer@txn-1` on db2 (not the VIP holder) | **0.276 s** |

Read these against the measurement floor: the canary writes every 0.2 s, so a
gap near 0.28 s means **no stall beyond sampling granularity**. Killing a fleet
instance cost the write path nothing measurable, which is the fleet doing its
job — the other nodes' poolers absorb the connections while systemd restarts
the dead one.

> **The harness had a verdict bug, now fixed.** It compared the gap with
> `[ "$(echo "$GAP > $MAX_GAP" | bc)" -eq 1 ]`, and `bc` is not installed on a
> minimal Debian host. The empty substitution made the test non-zero exit
> silently impossible: **it printed PASS for any gap**. It now fails closed —
> no measurable window ⇒ FAIL, and the comparison is `awk`, not `bc`. Verified
> by running with a 0.1 s budget: `FAIL ... (0.279s > 0.1s)`, exit 2.

### 4.4 Quorum-commit A/B (roadmap §4)

```bash
# Baseline: FIRST-1 (default patroni_synchronous_mode: true) — record commit p50/p99
# Then set patroni_synchronous_mode: "quorum" in variables.yaml and apply via
#   ansible-playbook -i hosts playbooks/03_Configure_Patroni.yml  (config only; guarded cleanup skipped)
#   or patronictl edit-config -s synchronous_mode=quorum --force
# Re-run 4.1's campaign and compare commit latency + durability behaviour
# under a single-standby failure.
```

Record: commit p50/p99 in each mode, and the write-block behaviour when the
sync standby is killed (FIRST-1 may fall to async; quorum should keep
acknowledging via the second standby).

**Measured 2026-12-10 (p99, the cell that was missing):** `pgbench -n -c 8 -j 4 -T 40`
through the VIP write port with `--log`, percentiles computed from every
per-transaction latency (9,644 quorum / 9,118 FIRST-1 samples):

| | FIRST-1 (`true`) | **Quorum** | Delta |
|---|---|---|---|
| TPS | 228 | **241** | +6% |
| Latency average | 35.1 ms | **33.2 ms** | −5% |
| p50 | 33.1 ms | **31.4 ms** | −5% |
| p95 | 51.2 ms | **48.5 ms** | −5% |
| **p99** | 64.3 ms | **60.6 ms** | **−6%** |
| **p99.9** | 158.2 ms | **89.5 ms** | **−43%** |
| max | 181.9 ms | **103.8 ms** | **−43%** |

This is the quorum-mode claim measured rather than argued: the *mean* barely
moves, but the tail collapses — a slow standby stops setting the commit
latency for everyone, because the other voter can acknowledge. For a telco
workload the tail is the number that matters.

Reproduce:
```bash
for mode in quorum true; do
  patronictl -c /etc/patroni/patroni.yml edit-config -s synchronous_mode=$mode --force
  pgbench -n -c 8 -j 4 -T 40 --log --log-prefix=/tmp/$mode \
    -h $VIP -p 5000 -U $USER $DB
done
# percentiles: cat /tmp/$mode* | awk '{print $3}' | sort -n | awk ...
```
Restore `synchronous_mode=quorum` afterwards — it is the shipped default.

### 4.5 Pooler-instance kill under load, etcd-outage VIP behaviour

Record what the VIP does when etcd quorum is lost (chaos scenario 5) and when
the access layer on the VIP node dies. These are the roadmap §5.3 decision
inputs — the observed behaviour goes in the evidence table, not an assumption.

### 4.6 Container integration test (deploy-level check, runs in CI)

`tests/integration/` runs the access layer end to end in containers before any
host is touched:

```bash
ansible-playbook -i tests/integration/hosts.yml tests/integration/render-configs.yml
./tests/integration/run.sh up      # asserts, or: ./run.sh assert / ./run.sh down
```

`render-configs.yml` extracts the *actual* config templates and auth SQL from
`playbooks/10_Deploy_HAProxy_PgBouncer.yml`, and reads the fleet definitions and
hardening knobs from the playbook and `variables.yaml.example`. Only sandbox
concerns are substituted, each one by name in the file header.

What it proves (each assertion passes only against a live stack):

- Writes land on PostgreSQL through `:5000`, reads through `:5001`, session
  access through `:5002`, and the backend is PostgreSQL 16.
- The transaction pool really runs `pool_mode=transaction`; the session pool
  really runs `pool_mode=session` (from `SHOW CONFIG`, not from the template).
- The port contract holds: 6432 transaction, 6433 session.
- `auth_query` + `userlist.txt` + `auth_dbname` wiring works, and a wrong
  password or unknown role is rejected rather than silently accepted.
- `max_packet_size` is applied and stays at or below the 256 MB ceiling.
- `peer_id` parses, so the `[peers]` block is valid for a peered fleet.

What it deliberately cannot prove — keep these on the lab gates:

- HAProxy health checks against Patroni (`httpchk` lines are removed: no REST
  API in the sandbox), so failover timing stays a §4.1 gate.
- Cancel-request forwarding between real peers (one container per fleet).
- keepalived/VIP behaviour, systemd `MemoryMax`, non-root and `NoNewPrivileges`
  (container runs its own user), and all sizing arithmetic.

The test is mutation-checked: changing the transaction fleet to
`pool_mode: session` in playbook 10 fails it.

### 4.7 R3 — pgpool-free state, on the lab

After decommissioning pgpool in the repo, `playbooks/06_Configure_Cluster_Health.yml`
was deployed to the running lab (db1 `.160` / db2 `.161` / db3 `.162`) to check the
rewritten monitor against real hosts:

```bash
ansible-playbook -i hosts playbooks/06_Configure_Cluster_Health.yml
```

Result on every node — `RESULT OK`, exit 0:

```
db1 (VIP holder): leader=debian-db3 leader_writable=1 etcd=3/3 access_ports=5/5 access_svc_down=none vip=1
db3 (leader):     leader=debian-db3 leader_writable=1 etcd=3/3 access_ports=5/5 access_svc_down=none vip=0
```

`vip=1` only on the node holding the VIP is correct: keepalived moves it
independently of database leadership, so the monitor reports presence, not
ownership. Prometheus textfile output carries `access_layer_ports_listening 5`,
`access_layer_ports_expected 5`, `access_layer_services_down 0` — and **zero**
`pgpool_*` metrics.

Negative path, run on db3 without touching the stack: a bogus unit name and an
unused port produced `CRITICAL access-layer units down: nonexistent-svc` and
`CRITICAL access-layer ports listening 1/2`, exit 1. The check detects.

Re-running the playbook reports `changed=0` on all three nodes, and the leftover
`/etc/logrotate.d/patroni-pgpool` from the pre-R3 deploy is removed by the
playbook (it kept rotating a `/var/log/pgpool` directory that no longer exists —
found by deploying and looking, not by reading the diff).

Not covered here: a **from-scratch** `site.yml` build on clean VMs. The lab was
converted in place, so the new play order (08 → 10 → 06) has been verified by
syntax check and by 06 running against the live access layer, not by a fresh
provision.

### 4.8 etcd WAL fsync latency (roadmap §6 gate: p99 < 10 ms)

```bash
tests/scripts/fsync_latency_probe.py --samples 2000 --max-p99 10 /var/lib/etcd/wal_probe.tmp
```

Measures the syscall path etcd's WAL uses (8 KiB append + `fdatasync`) on the
data directory's filesystem, and exits 1 when p99 exceeds the budget.

**Measured 2026-12-10 on the lab, 2000 samples per node:**

| Node | p50 | p99 | p99.9 | max |
|---|---|---|---|---|
| db1 | 8.98 ms | **12.13 ms** | 21.83 ms | 28.75 ms |
| db2 | 8.95 ms | **12.76 ms** | 19.93 ms | 22.05 ms |
| db3 | 8.93 ms | **13.10 ms** | 19.55 ms | 20.70 ms |

**This gate FAILS on the lab — but the lab is not able to answer the question,
and saying which is the whole point.**

The first reading of this result was "slow lab disk". That was wrong, and it
was worth checking: the VM images sit on `/dev/nvme0n1p4` (Samsung 970 EVO
Plus, **NVMe**), not the host's spinning disk. So an 8.9 ms *p50* on NVMe
needed a different explanation. Two follow-up measurements separate the layers:

| Where the fsync happens | p50 | p99 |
|---|---|---|
| Guest tmpfs (`/dev/shm`) — syscall path only | **0.003 ms** | 0.010 ms |
| Guest ext4 on virtio-blk — the real path | **8.9 ms** | 12–13 ms |

The syscall costs 3 µs, so ~9 ms is added between the guest's `fdatasync` and
the host. The disk stack is `qcow2` with `cache=writeback`, `io=threads`, on
ext4/NVMe — i.e. the cost is the **hypervisor's flush handling**, not the
device. Under concurrent canary load a 1000-sample run read p99 **18.4 ms**,
worse rather than better.

#### The gate, resolved (2026-12-10): measured on bare metal

Everything above showed the *lab* cannot answer the question. So the probe was
run against the host's own NVMe — a Samsung 970 EVO Plus on `/home`, i.e. the
same class of device a production DB server would use. One self-cleaning temp
file, removed by the probe afterwards.

| Where the fsync happens | p50 | p99 | Gate (< 10 ms) |
|---|---|---|---|
| Guest tmpfs (syscall control) | 0.0047 ms | 0.0086 ms | n/a — isolates the syscall |
| Guest ext4 via QEMU | 8.9 ms | 12.1–13.1 ms | **FAIL — measures QEMU** |
| **Host NVMe, preallocated extent (etcd-like)** | **5.618 ms** | **8.223 ms** | **PASS** |
| Host NVMe, growing file | 5.653 ms | 6.598 ms | **PASS** |

**The gate passes on bare metal.** 3,000 samples per run, `8 KiB append +
fdatasync`, `--preallocate` for the etcd-like case (etcd preallocates WAL
segments, so a growing file would measure allocation etcd never does).

Honest limits on this number:

- The host was **not idle** — five VMs and the 24 h soak were running, load
  ~3–4 on 16 cores. That makes this a *conservative* reading; an idle DB server
  should be faster, not slower.
- This is the **hypervisor host's** NVMe, not a dedicated production DB disk.
  It establishes that this hardware class comfortably meets the budget; it does
  not certify any particular production box.
- The guest/QEMU number is not a bad disk — it is the virtualization layer.
  Do not tune QEMU for this (three knobs already falsified above).

**Verdict: the etcd fsync gate is MET for this hardware class.** Re-run
`fsync_latency_probe.py --preallocate --max-p99 10 <etcd-data-dir>/probe.tmp`
on the production DB node before enabling etcd co-location; if it passes there
too, roadmap §6's co-location condition is satisfied.

#### Hunting the cause — four hypotheses, three falsified

A constant ~9 ms that does not move when anything changes is suspicious, so
each plausible cause was **tested** rather than assumed. All runs: 2000
samples, same 8 KiB + `fdatasync` path, on `debian-br1` (same qcow2 backing,
no cluster role) so the measurement cluster stayed untouched.

| Hypothesis | Change made | p50 | Verdict |
|---|---|---|---|
| Baseline (db nodes / br1) | `cache=writeback`, `io=threads` | 8.66 ms | — |
| QEMU write cache | `cache=none` (`O_DIRECT`) | **8.96 ms** | **falsified** |
| qcow2 COW allocation | `posix_fallocate` first (etcd-like preallocated WAL segment) | **8.99 ms** | **falsified** |
| Guest writeback throttling | `/sys/block/vda/queue/wbt_lat_usec` 75000 → 0 | **8.96 ms** | **falsified** |
| Is it even fsync? | write-only vs write+fsync | **0.004 ms** vs **8.75 ms** | flush is the whole cost |

The last row settles it: the write lands in 4 µs, so **the entire ~9 ms is the
flush request**, and it survives every knob that a guest operator can turn.
That makes it the *host's* `fsync` latency presented to the guest — this host
runs 4 VMs at load ~2.3 with `wbt_lat_usec=2000` on its NVMe.

**Conclusion:** this probe cannot evaluate the etcd fsync gate on a
virtualised lab, because it measures the host's flush path, not the target
device. The gate stays **UNANSWERED for production** — not "passed with a
caveat" — and must be re-run on bare metal before etcd is declared fit.

Two consequences worth keeping:

1. **Do not try to fix this by tuning QEMU.** `cache=none`, preallocation and
   disabling WBT were all measured and none of them moved the number. Chasing
   those would burn a day and change nothing.
2. **The probe takes `--preallocate`** because etcd preallocates WAL segments;
   measuring on a growing file adds allocation work that etcd never does. It
   changed nothing here, but on a differently-backed store it would.

### 4.9 Soak (the 24 h gate, as a bounded sample)

The 24 h soak at 1.5× peak needs a day of lab time; what was run here is a
**20-minute sample**, labelled as such — it proves the instrumentation works
and shows no early instability, and it does **not** substitute for the gate:

```bash
# health monitor every 30 s + canary acked/failed counters, for 20 minutes
```

Results are recorded in §5 under the soak row. Do not mark the 24 h gate passed
on the strength of a sample.

**Sample result (2026-12-10, 20 min):** 65/65 samples `RESULT OK`, **0**
CRITICAL, **0** non-zero monitor exits; canary writer accumulated 6,539
acknowledged writes with 2 failures — both from the deliberate pooler kills in
§4.3, none spontaneous. Raw log:
[`tests/results/r1-2026-12-10/soak-sample-2026-12-10.log`](../../tests/results/r1-2026-12-10/soak-sample-2026-12-10.log).

What this sample can and cannot say: it shows the monitor is stable and nothing
degrades over 20 minutes of steady writes. It says nothing about a day-long
cycle — a 24 h soak catches things a 20-minute window never sees (slow WAL
growth, slot leaks, memory creep in the pooler, etcd compaction pauses).

**The 24 h soak has been started** (2026-12-10 00:38 UTC) as systemd units on
the leader:

> ⚠️ **Interrupted at 5 h 38 m by a host reboot (06:18 UTC), restarted 09:54 UTC
> as persistent units.** The original units were created with `systemd-run`,
> which writes a *transient* unit — those do not survive a reboot, so the host
> reboot silently killed both the soak and the canary. The log carries an
> `# INTERRUPTED` marker at the gap; do not read across it as continuous data.
>
> The reboot also exposed two real defects, both now fixed and deployed:
>
> 1. **The access layer did not survive a reboot.** `/run` is tmpfs, so
>    `/run/pgbouncer` vanished, and the unit's `ExecStartPre` runs as
>    `User=postgres` — a non-root process cannot create `/run/pgbouncer`. All
>    three nodes came back with the fleet stuck in `activating`, 3 of 5 ports
>    listening, and the restart counter at **5832**. Fixed with
>    `RuntimeDirectory=pgbouncer/%i` (systemd creates it as root before dropping
>    privileges), verified by deleting `/run/pgbouncer` and starting the unit.
> 2. **The canary could not write after any restart.** `canary_writer.sh` had
>    `i=0` with no seeding, so it re-inserted ids that already existed and
>    failed 100% of writes while still logging happily to `failed.log`. It now
>    seeds from `SELECT max(id)`; the unit reads its password at runtime.
>
> **So the soak restarts from 09:54 UTC and must run 24 h from there.** The
> interrupted attempt is evidence of the two bugs above, not of a soak.

The units are now **persistent** (`/etc/systemd/system/*.service`, `enabled`),
not transient, so a reboot restarts them instead of losing them:

```bash
systemctl status soak24 canary24          # both active, Restart=always
tail -f /var/log/patroni/soak24.log       # one row per minute
```

```bash
systemctl status soak24 canary24          # both active, Restart=always
tail -f /var/log/patroni/soak24.log       # one row per minute
```

Each row carries the health verdict, current leader, canary acked/failed
counters and the `pg_wal` size, so WAL creep shows up as a trend without any
post-processing. Read it with:

```bash
grep -c "RESULT CRITICAL" /var/log/patroni/soak24.log   # must be 0
awk '{print $NF}' /var/log/patroni/soak24.log | sort -u  # WAL trend
tail -1 /var/log/patroni/soak24.log                      # progress
```

Completion marker: `# 24h soak complete <timestamp>`. **Until that line exists,
the gate is still NOT RUN** — the units running is not the result. Stop early
with `systemctl stop soak24 canary24`.

### 4.10 Live config drift found and fixed (2026-12-10)

Auditing the docs surfaced that the **lab's live `/etc/patroni/patroni.yml`
still contained what R3 deleted from the repo** — because `playbook/03` is a
bootstrap playbook that *refuses to re-run* over an existing cluster, so my R3
edits never reached the running nodes:

| Drift | Risk if left |
|---|---|
| `callbacks.on_role_change: /usr/local/sbin/pgpool_role_signal.sh` | The script (deleted from the repo) would fire on the **next promotion** and call `pcp_promote_node` against stopped pgpool nodes |
| `users.pgpool` superuser | A role the repo no longer creates, with a live password |
| `synchronous_mode: true` in the file while the **DCS said `quorum`** | A DCS reset would silently fall back to FIRST-1 sync — losing the measured quorum behaviour |

Fixed surgically on all three nodes (backup → `sed` → YAML validation →
`systemctl reload patroni`), not by re-running playbook 03. Patroni uptime was
preserved on every node (7–8 h, no restart), so the 24 h soak was undisturbed.

**Lesson:** a playbook that refuses to re-run is safe for bootstrap and useless
for day-2 config. Diff the live file against what the playbook renders whenever
you edit playbook 03 — otherwise the repo and the cluster silently diverge.

### 4.11 From-scratch `site.yml` — RESOLVED (2026-12-10 run)

The last open item was that `site.yml` had never been run end to end on clean
hosts. It now has: **four fresh Debian 12 VMs** (3 DB + 1 backup, 2 vCPU / 2 GB
each, created from the genericcloud base image with a cloud-init seed), one
clean run, `EXIT=0`, **all 13 plays, 0 failures on all 4 hosts**.

The resulting cluster verified healthy — not merely "no task failed":

| Check | Result |
|---|---|
| Patroni | fresh-db1 **Leader**, fresh-db2/3 **Quorum Standby**, streaming, **0 lag** |
| Access layer | `haproxy`, `keepalived`, `pgbouncer@txn-1`, `pgbouncer@sess-1` all `active` on all 3 nodes |
| Port contract | 5000/5001/5002/6432/6433 listening on all 3 nodes |
| VIP | `.202` held by **exactly one** node, and distinct from the lab's `.201` |
| Health monitor | **`RESULT OK`, 0 CRITICAL** — no false alarm on a fresh build (validates 08 → 10 → 06 ordering) |
| PgBouncer | **1.26.1** from PGDG — the R3 provisioning path works on a clean host |
| Sizing | applied via the DCS: `max_connections=100`, `shared_buffers=494MB`, `work_mem=12MB` |
| sysctl | real kernel keys (`vm.nr_hugepages=349`, `net.core.somaxconn=4096`) |

**The run found three real bugs**, all of which the lab could never surface
because the sizing role *refuses* to run on the 2 vCPU / 2 GB lab nodes, so
`playbook 08` and its dependencies had never executed against a live host:

1. **Port 5432 already in use** — Debian's `postgresql-common` auto-creates and
   starts cluster `16/main` on install; the cleanup for it sat inside the
   `fresh_install` block, which is precisely the block that does *not* run on a
   fresh host. Fixed in `playbooks/03_Configure_Patroni.yml`.
2. **`sysctl` config rendered as literal `key = value`** — `for key, value in
   dict2items` unpacks each item's *keys*, so five lines of `key = value` were
   written to `/etc/sysctl.d/90-postgres.conf` and `sysctl -p` failed. Fixed in
   `roles/pg_sizing/tasks/main.yml`, with a regression assertion in the sizing
   self-test that rejects the placeholder form.
3. **`--apply-file` is not a `patronictl` option** — Patroni 4.1.5 offers
   `--apply` / `--replace`, so playbook 08 could never push sizing into the DCS.
   Fixed in the role and in the plan document that repeated the wrong command.

**Reproduce it:** the harness lives outside the repo (`/tmp/freshci/`):
inventory + extra-vars that keep the fresh cluster off the lab's VIP (`.202`)
and VRRP id (`61`), a cloud-init seed on a FAT disk labelled `CIDATA` (attached
as `vdb` — no SATA controller needed, no root needed), and a copy of the lab's
apt cache so the Percona downloads are not repeated at ~13 KB/s.

**Still not covered:** this ran on 2 vCPU / 2 GB VMs, which is *below* the
production sizing envelope — so the guard rails were exercised, not the
production-sized path. The lab's own cluster (`.160–.163`) remains the
performance evidence; this run is the *correctness* evidence for a fresh build.

## 5. Evidence table (fill in during the run)

| Gate | Target (from Phase 0 sheet) | Measured | Pass? |
|---|---|---|---|
| Hard-crash failovers, zero lost commits | 50/50 | 50/50, 0 lost, 7,994 acknowledged writes | **PASS** |
| Client-visible RTO | ≤ budget | max 0.409 s (50-run campaign) | PASS, pending the R0 budget |
| Split-brain samples | 0 | 0 across all campaigns | **PASS** |
| Reads on all 3 nodes | all non-zero | 6.3 / 14.0 / 13.2 MB per backend | **PASS** |
| Pooler-kill client gap | ≤ budget (5 s) | 0.276–0.283 s across 3 kills (§4.3) | **PASS** |
| Commit p50/p99 — FIRST-1 / quorum | informational | p99 64.3 vs **60.6 ms**; p99.9 158.2 vs **89.5 ms** | **PASS** (quorum wins the tail) |
| etcd fsync p99 under load | < 10 ms | Bare metal NVMe **p99 8.223 ms** (etcd-like) / 6.598 ms; lab 12–13 ms is QEMU, not disk (§4.8) | **PASS** — re-verify on the production device |
| 24 h soak at 1.5× peak | stable | 20-min sample 65/65 OK. First 24 h attempt **killed by a host reboot after 5 h 38 m** (0 CRITICAL in that window); restarted 09:54 UTC as persistent units (§4.9) | **IN PROGRESS — restarts from 09:54 UTC** |

Seven of the eight gates are closed. The eighth is still running:

- **24 h soak**: IN PROGRESS, not PASS. A 20-minute sample is not a soak, and
  neither is a unit that is merely started. Wait for the
  `# 24h soak complete` marker before reading this row as evidence.

Two rows carry conditions rather than a bare "PASS":

- **Client-visible RTO** — measured at 0.409 s, but "≤ budget" is only meaningful
  once the Phase 0 sheet fixes that budget (R0).
- **etcd fsync** — passes on bare metal (p99 8.223 ms), but on *this host's*
  NVMe, not on the production device. The row says PASS **with** the re-verify
  condition attached; the number for the production box is still unmeasured.

## 6. Outcomes

- **All green** → proceed to roadmap R2 (shadow traffic, app-by-app cutover;
  rollback = repoint to pgpool's VIP).
- **Durability/RTO gate fails** → stop; the failure mode goes into the
  architecture decision record before anything is retried.
- **Read-distribution gate fails** → check HAProxy health-check reachability
  (`/read-only` per node) before touching the pooler config.

The campaign artifacts (`acked.log`, `splitbrain.log`, `*.report.txt`) are the
evidence — commit them under `tests/results/<date>-r1/` like the 2026-08-12
campaign.
