# Deployment Method B — Manual (No Ansible)

This is the by-hand path. Follow it top to bottom and you end up with **the same cluster
`ansible-playbook -i hosts site.yml` builds**, and you can then operate it with the by-hand
versions of the day-2 playbooks in [Part B](#part-b--day-2-operations-by-hand).

It is written for people who want to see and type every step — not as a lesser path. It is kept
in lockstep with the playbooks (see [Keeping this document honest](#keeping-this-document-honest)).

| Phase | What | Playbook it mirrors |
|---|---|---|
| 0 | OS preparation | — (the playbooks do **not** do hostnames, hosts file, firewall or time sync) |
| 1 | Install packages | `01_Install_Percona.yml` |
| 2 | etcd | `02_Configure_Etcd.yml` |
| 3 | Size the cluster, then Patroni + PostgreSQL | `07` (the numbers) + `03_Configure_Patroni.yml` |
| 4 | pgBackRest | `04_Configure_Pgbackrest.yml` |
| 5 | Kernel settings + DCS parameters | `07_Apply_Sizing.yml` |
| 6 | HAProxy + PgBouncer + VIP | `09_Deploy_HAProxy_PgBouncer.yml` |
| 7 | Self-heal and health monitor | `05_Configure_Cluster_Health.yml` |
| 8 | TLS (optional, **do it before Phase 2**) | `08_Generate_TLS.yml` |
| 9 | PMM (optional, disabled by policy) | `06_Install_Pmm_Monitoring.yml` |
| — | Verify the whole build | — |
| B | Day-2: switchover, config change, minor update, reinit, PITR, replace node/etcd member, rotate certificates, major upgrade, rollback | `10`–`18` |

`site.yml` runs `01 → 02 → 03 → 04 → 07 → 09 → 05`; the phases above follow that order. The order
is load-bearing: the health monitor (7) checks the access layer (6), so installing it earlier
reports CRITICAL on a fresh build.

---

## How to read this document

**What was and was not verified.** Be clear about what you are trusting:

- Every file below that the playbooks write from a template was diffed against the **real**
  template rendered with the example values: `patroni.yml` (compared as parsed YAML), the etcd,
  Patroni, PgBouncer, HAProxy, self-heal, health-monitor and pgBackRest units and timers,
  `haproxy.cfg`, the PgBouncer instance files (the generator in Phase 6.4 was run for 1, 2 and 3
  instances), `keepalived.conf`, both `pgbackrest.conf` files, the SSH configs, `wait_for_etcd.sh`,
  the auth-query SQL, the sysctl file and the DCS parameter file. Comments and blank lines are
  ignored in that comparison. The comparison was mutation-tested (changing `ttl`, an HAProxy check
  interval, `peer_id` and a sysctl value each turned it red). The Phase 8 certificate commands were
  run and the certificates verified against the CA, and every shell block passes `bash -n`.
- The sizing formulas were checked against the repo's own sizing self-test (three hardware
  profiles) and against a render of the real sizing role for the worked example.
- The **commands** are transcribed from the playbooks task by task. The playbooks themselves were
  run live on a Debian 12 lab.
- **What was run by hand, with no Ansible.** On a four-VM Debian 12 lab (three DB nodes and a backup
  host, 2 vCPU / about 2 GB each, hence the small-VM column in Phase 3a), a reader followed this
  document literally and ran: Phases 0-7 and the verify checklist end to end (leader plus two quorum
  standbys streaming with zero lag, `psql` through the VIP on 5000/5001/5002 and the PgBouncer
  ports, the VIP on exactly one node, pgBackRest `check` and a full backup, monitor `RESULT OK`);
  and, each once, Part B.0, B.1, B.2, B.4, B.5 (a real point-in-time restore), B.6, B.7 and B.9
  (16 → 17 upgrade, and a separate rollback before the new server was started). A canary writer
  through the VIP during B.1-B.7 acknowledged 2539 writes and lost none; planned switchovers cost
  7.8-8.9 s of client-visible write pause. **B.3 was only rehearsed** (no newer minor was available,
  so the upgrade step itself was a no-op). Every defect that run found is fixed in the text above.
- **What was not run:** Phase 8 (TLS) and therefore B.8 and every TLS variant, Phase 9 (PMM),
  anything on RHEL (the RHEL branches are transcribed from the playbooks only), dedicated etcd
  hosts, PostgreSQL 18, and any production workload. This is a lab rehearsal, not production proof:
  rehearse on a staging cluster first.

**Example values** (the same ones `variables.yaml.example` and `hosts.ini.example` use). Replace
them everywhere:

| Thing | Example | `variables.yaml` name |
|---|---|---|
| DB nodes | `db1` 192.168.122.150, `db2` .151, `db3` .152 | `[pg_nodes]` in the inventory |
| Backup node | `db-backup` 192.168.122.153 | `[pg_backrest]` |
| Client VIP | 192.168.122.201 (/24) | `haproxy_vip_address`, `vip_cidr` |
| Client subnet in `pg_hba` | 192.168.122.0/24 | `pg_hba_subnets` |
| Cluster scope / DCS namespace / name | `maruf` / `percona_lab` / `cluster_1` | `patroni_scope`, `patroni_namespace`, `cluster_name` |
| PostgreSQL major | 16 | `pg_version` |
| etcd token | `PostgreSQL_HA_Cluster_1` | `etcd_token` |
| Passwords | `CHANGE_ME_*` | `postgres_password`, `replicator_password` (user `replicator`), `patroni_admin_password` (user `admin`), `percona_password` (user `percona`), `pgbouncer_auth_password` (user `pgbouncer_auth`) |
| Worked-example hardware | 4 vCPU, 16 GB RAM, no separate WAL volume | — |

Generate real passwords (`openssl rand -base64 24`) and keep them in one `0600` file on your
admin host. **Hostnames must equal the node names** (`db1`…): etcd `--name` and Patroni `name`
both use the short hostname, and several day-2 steps look members up by it.

**Which node.** "All nodes" means db1–db3 and db-backup. "DB nodes" means db1–db3. Lines marked
`# <- per node` change on each node.

**Debian vs RHEL.** Where the two differ there is one block for each.

| | Debian / Ubuntu | RHEL / CentOS Stream 9 |
|---|---|---|
| `base_data_dir` | `/postgres/data/16` | `/var/lib/pgsql/16` |
| `data_dir` | `/postgres/data/16/maruf` | `/var/lib/pgsql/16/data/maruf` |
| PostgreSQL `bin_dir` | `/usr/lib/postgresql/16/bin` | `/usr/pgsql-16/bin` |
| Patroni binary | `/bin/patroni` | `/usr/bin/patroni` |
| PgBouncer binary | `/usr/sbin/pgbouncer` | `/usr/bin/pgbouncer` |
| `psql` | `/usr/bin/psql` | `/usr/pgsql-16/bin/psql` |
| postgres user's `~/.ssh` | `/var/lib/postgresql/.ssh` | `/var/lib/pgsql/.ssh` |

The examples below show Debian paths. For RHEL substitute the table above everywhere (including
`data_dir`/`bin_dir` in `patroni.yml` and `pg1-path` in `pgbackrest.conf`).

Everything runs as `root`.

---

## Phase 0 — OS preparation (all nodes)

The playbooks assume this is already done. They do not configure hostnames, `/etc/hosts` (except
pgBackRest entries), the firewall or time synchronisation.

```bash
# 1. Hostname — must equal the inventory/node name
hostnamectl set-hostname db1        # <- per node: db1, db2, db3, db-backup

# 2. /etc/hosts — identical on every node
cat >> /etc/hosts <<'EOF'
192.168.122.150  db1
192.168.122.151  db2
192.168.122.152  db3
192.168.122.153  db-backup
EOF

# 3. Clocks: run chrony or systemd-timesyncd on every node (etcd and Patroni timing assume it).
```

**Ports to allow** between the nodes (the lab has no firewall, so the playbooks never open any):

| Port | Between | Purpose |
|---|---|---|
| 2379, 2380 /tcp | DB nodes (etcd members) | etcd client, peer |
| 5432 /tcp | DB nodes ↔ DB nodes | replication, `pg_rewind`, base backups |
| 8008 /tcp | DB nodes ↔ DB nodes | Patroni REST (HAProxy health checks hit every node's `:8008`) |
| 22 /tcp | db-backup ↔ DB nodes | pgBackRest over SSH, both directions |
| 5000, 5001, 5002, 6432, 6433 /tcp | clients → VIP / DB nodes | the access-layer port contract |
| IP protocol 112 (VRRP) | DB nodes | keepalived |

```bash
# RHEL example
firewall-cmd --permanent --add-port={2379,2380,5432,8008,5000,5001,5002,6432,6433}/tcp
firewall-cmd --permanent --add-rich-rule='rule protocol value="vrrp" accept'
firewall-cmd --reload
# Debian/Ubuntu (UFW) example
for p in 2379 2380 5432 8008 5000 5001 5002 6432 6433 22; do ufw allow $p/tcp; done
ufw allow in proto vrrp   # if your ufw lacks 'proto vrrp', add an iptables rule for protocol 112
```

---

## Phase 1 — Install packages (playbook 01)

Same set on all four nodes (the playbook installs the full set on the backup node too).

### Debian / Ubuntu

```bash
# Locale (DB nodes)
grep -q '^en_US.UTF-8 UTF-8' /etc/locale.gen || sed -i 's/^#\s*en_US\.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen
locale -a | grep -qix 'en_US.utf-\?8' || locale-gen en_US.UTF-8
printf 'LANG=en_US.UTF-8\nLANGUAGE=en_US:en\nLC_ALL=en_US.UTF-8\n' > /etc/default/locale
update-locale LANG=en_US.UTF-8 LANGUAGE=en_US:en LC_ALL=en_US.UTF-8

# Percona repository
apt-get update && apt-get install -y curl wget gnupg2 ca-certificates
wget -O /tmp/percona-release_latest.deb https://repo.percona.com/apt/percona-release_latest.generic_all.deb
apt-get install -y /tmp/percona-release_latest.deb
percona-release setup ppg-16
apt-get update

# Packages
apt-get install -y percona-postgresql-16 percona-postgresql-client-16
apt-get install -y python3 python3-psycopg2 python3-pip python3-etcd python3-yaml jq
apt-get install -y etcd percona-patroni percona-pgbackrest

# The packaged "16/main" cluster auto-starts on :5432 and would take Patroni's port,
# now and after every future package upgrade or reboot. Disable and stop it.
sed -i -E 's/^(auto|manual|disabled)\s*$/disabled/' /etc/postgresql/16/main/start.conf
systemctl stop postgresql@16-main
```

> The playbook also installs `docker.io` for the PMM client. Skip it unless you do Phase 9.

### RHEL / CentOS Stream 9

```bash
# Locale (DB nodes)
printf 'LANG=en_US.UTF-8\nLC_ALL=en_US.UTF-8\n' >> /etc/locale.conf

# Repositories
dnf install -y curl wget gnupg2 ca-certificates epel-release
dnf config-manager --set-enabled crb
dnf install -y https://repo.percona.com/yum/percona-release-latest.noarch.rpm
percona-release setup ppg-16
dnf makecache

# Packages
dnf install -y percona-postgresql16-server percona-postgresql16-contrib percona-pg_stat_monitor16
dnf install -y python3 python3-psycopg2 python3-pip python3-etcd python3-yaml jq libssh2 libmemcached
dnf install -y etcd percona-patroni percona-pgbackrest
```

---

## Phase 8 first, if you want TLS

TLS on etcd and the Patroni REST API cannot be switched on later by any playbook, and by hand it
is a planned migration. If you want it, **do [Phase 8](#phase-8--tls-optional-before-phase-2) now**
(after Phase 1, before Phase 2) and use the TLS variants in Phases 2, 3, 6 and 7.

---

## Phase 2 — etcd (db1, db2, db3) — playbook 02

etcd runs on the DB nodes (co-located). For dedicated witness hosts see the playbook's
`etcd_group` option; the steps below are the same, run on those hosts, with the DB nodes only
getting Patroni.

```bash
# Data directory must be on persistent storage — refuse tmpfs/ramfs
mkdir -p /var/lib/etcd && chmod 0755 /var/lib/etcd
findmnt -n -o FSTYPE --target /var/lib/etcd       # must NOT print tmpfs or ramfs

# Debian only: the etcd package auto-starts a bogus single-member cluster with its own unit.
# If this prints a process, stop it and remove its data before installing ours.
if pgrep -af "/usr/bin/etcd --config-file"; then
  systemctl stop etcd
  rm -rf /var/lib/etcd/default.etcd
fi
```

**Timing guard.** The default ("fast") timing — heartbeat 100 ms, election timeout 1000 ms — is
only safe on a disk whose WAL fsync p99 stays under about 10 ms. Measure it with the repo's probe
(copy `playbooks/files/fsync_latency_probe.py` to the node):

```bash
python3 fsync_latency_probe.py --samples 1000 --preallocate --max-p99 10 /var/lib/etcd/fsync_probe.tmp
# exit 0: fast profile is fine. exit 1: over budget — use the conservative profile below
# (the playbook refuses the fast profile on a fresh member in that case).
rm -f /var/lib/etcd/fsync_probe.tmp
```

| Profile | `--heartbeat-interval` | `--election-timeout` |
|---|---|---|
| fast (default) | 100 | 1000 |
| conservative | 1000 | 5000 |

`--quota-backend-bytes` is 25 % of RAM clamped to 2–8 GiB: `RAM_MB × 262144`, minimum
`2147483648`, maximum `8589934592` (a 16 GB host: `4294967296`).

```bash
cat > /etc/systemd/system/etcd.service <<'EOF'
[Unit]
Description=etcd key-value store
Documentation=https://etcd.io/docs/
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/etcd \
  --data-dir=/var/lib/etcd \
  --name db1 \
  --initial-advertise-peer-urls http://192.168.122.150:2380 \
  --listen-peer-urls http://192.168.122.150:2380 \
  --advertise-client-urls http://192.168.122.150:2379 \
  --listen-client-urls http://0.0.0.0:2379 \
  --initial-cluster db1=http://192.168.122.150:2380,db2=http://192.168.122.151:2380,db3=http://192.168.122.152:2380 \
  --initial-cluster-state new \
  --initial-cluster-token PostgreSQL_HA_Cluster_1 \
  --auto-compaction-mode=periodic \
  --auto-compaction-retention=1h \
  --quota-backend-bytes=4294967296 \
  --heartbeat-interval=100 \
  --election-timeout=1000

Restart=always
RestartSec=5
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF
```

Per node, change only `--name` and the three `192.168.122.150` addresses that are this node's own
(`--initial-advertise-peer-urls`, `--listen-peer-urls`, `--advertise-client-urls`). The
`--initial-cluster` list, token and timing are identical everywhere.
`--initial-cluster-state new` is for the **first** start; etcd ignores it once the member
directory exists, and a **replacement** member is started with `existing` (see Part B).

```bash
systemctl daemon-reload
systemctl enable --now etcd       # start all three within a minute or so; quorum needs 2 of 3

export ETCDCTL_API=3
EP=http://192.168.122.150:2379,http://192.168.122.151:2379,http://192.168.122.152:2379
etcdctl --endpoints=$EP member list
etcdctl --endpoints=$EP endpoint health --cluster       # all three "is healthy"
```

**TLS variant.** Use `https://` in all the URLs above and add these flags to `ExecStart` (before
the `--auto-compaction-mode` line, each ending in ` \`):

```
  --cert-file=/etc/etcd/tls/server.crt --key-file=/etc/etcd/tls/server.key \
  --trusted-ca-file=/etc/etcd/tls/ca.crt --client-cert-auth \
  --peer-cert-file=/etc/etcd/tls/peer.crt --peer-key-file=/etc/etcd/tls/peer.key \
  --peer-trusted-ca-file=/etc/etcd/tls/ca.crt --peer-client-cert-auth \
```

and give every `etcdctl` call `--cacert=/etc/etcd/tls/ca.crt --cert=/etc/etcd/tls/client.crt
--key=/etc/etcd/tls/client.key`.

---

## Phase 3 — Size the cluster, then Patroni + PostgreSQL (db1, db2, db3)

### 3a. Compute the sized values (playbook 07's numbers)

`patroni.yml` needs the hardware-derived PostgreSQL parameters from the start, so compute them
first. Inputs (the defaults in `group_vars/all/sizing_inputs.yml`): 3 connections per core, 4
pooled database/user pairs, `max_client_conn` 5000, `shared_buffers` 25 % of RAM, NVMe storage.

Let **C** = vCPUs and **R** = RAM in MB of the **smallest** DB node (cluster-wide values must
fit the smallest node), **W** = GB of the smallest `/pgwal` mount across the DB nodes (**200** if
you have no dedicated WAL mount), **B** = `max(3·C, 8)` the server-connection budget. `floor`
means round down.

| Parameter | Formula | Worked example: C=4, R=16384 MB, W=200 | Small VM: C=2, R=1979 MB, W=200 |
|---|---|---|---|
| `max_connections` | `max(B + 50, 100)` | B=12 → **100** | B=8 → **100** |
| `shared_buffers` | `min(floor(R·25/100), 65536)` MB | **4096MB** | **494MB** |
| `effective_cache_size` | `floor(R·0.65)` MB | **10649MB** | **1286MB** |
| `work_mem` | `clamp(floor((R − shared_buffers)·0.2 / (B·3)), 4, 256)` MB | **68MB** | **12MB** |
| `maintenance_work_mem` | `clamp(floor(R·0.05), 64, 2048)` MB | **819MB** | **98MB** |
| `wal_buffers` | `clamp(floor(shared_buffers·0.02), 16, 64)` MB | **64MB** | **16MB** |
| `max_worker_processes` | `max(C + 4, 8)` | **8** | **8** |
| `max_parallel_workers` | `max(floor(C/2), 2)` | **2** | **2** |
| `max_parallel_workers_per_gather` | `clamp(floor(C/8), 1, 4)` | **1** | **1** |
| `max_parallel_maintenance_workers` | `clamp(floor(C/4), 2, 8)` | **2** | **2** |
| `autovacuum_max_workers` | `clamp(floor(C/4), 3, 10)` | **3** | **3** |
| `random_page_cost` | nvme/ssd `1.1`, hdd `4.0` | **1.1** | **1.1** |
| `effective_io_concurrency` | nvme `200`, ssd `100`, hdd `2` | **200** | **200** |
| `max_wal_size` | `clamp(floor(W·0.25), 4, 64)` GB | **50GB** | **50GB** |
| `min_wal_size` | `max(floor(max_wal_size/4), 1)` GB | **12GB** | **12GB** |
| `max_slot_wal_keep_size` | `floor(W·0.4)` GB | **80GB** | **80GB** |
| `jit` | `on` if C ≥ 4, else `off` | **on** | **off** |
| `checkpoint_completion_target` / `huge_pages` | fixed | **0.9** / **try** | **0.9** / **try** |

Per host (use **H** = that host's vCPUs and **M** = its RAM in MB):

| Value | Formula | Example (H=4, M=16384) | Small VM (H=2, M=1979) |
|---|---|---|---|
| PgBouncer instances per fleet | `clamp(floor(H/8), 1, 4)` | **1** | **1** |
| PgBouncer `default_pool_size` | `max(floor(B / (4 · instances · 1.25)), 4)` | **4** | **4** |
| PgBouncer `reserve_pool_size` | `max(floor(default_pool_size/4), 2)` | **2** | **2** |
| PgBouncer `LimitNOFILE` | `5000 + default_pool_size·4 + 1024` | **6040** | **6040** |
| HAProxy `maxconn` | `min(floor(M·0.4·1024/64), 200000)` | **104857** | **12665** |
| pgBackRest `process-max` | `max(floor(H/4), 2)` | **2** | **2** |
| `vm.nr_hugepages` | `ceil(shared_buffers·1.15/2) + 64` | **2420** | **349** |
| dirty writeback MB (**D**) | `clamp(floor(M/256), 64, 256)` | **64** | **64** |

`vm.dirty_background_bytes` = D·1048576, `vm.dirty_bytes` = D·4194304, `vm.swappiness` = 1,
`net.core.somaxconn` = 4096.

**Guard rails — do these checks by hand; the playbook refuses to continue if one fails:**

1. The largest DB node is within 10 % of the smallest in both vCPUs and RAM (otherwise make them
   alike; the formulas size for the smallest).
2. `instances · 4 · (default_pool_size + reserve_pool_size) ≤ max_connections − 30`
   (example: 1·4·6 = 24 ≤ 70).
3. `shared_buffers + B·work_mem·3 + autovacuum_max_workers·maintenance_work_mem ≤ 0.8·R`
   (example: 4096 + 2448 + 2457 = 9001 ≤ 13107; small VM: 494 + 288 + 294 = 1076 ≤ 1583).

A 2 vCPU / ~2 GB lab VM **passes** all three checks with the formulas above (the last column of the
tables; confirmed by running the real sizing role's guard-rail tasks on those facts). Two things to
watch on a small VM: `vm.nr_hugepages` reserves memory immediately (349 pages = 698 MB of the
1979 MB), and with no dedicated `/pgwal` mount `W` is the 200 GB fallback, so `max_wal_size` is
50GB whatever the real disk size — lower `W` to what the volume can hold. If the VM misreports its
CPU or RAM (containers and cgroup-limited VMs show the host's), use the real limits for **C** and
**R**; the Ansible switches for the same thing are `sz_cores_override` / `sz_ram_mb_override`.

> Optional cross-check with the repo (changes nothing):
> `ansible-playbook -i hosts playbooks/07_Apply_Sizing.yml --check` prints the same numbers.

### 3b. Directories, watchdog, `patroni.yml`

```bash
# Directories (DB nodes). The data directory stays EMPTY: Patroni's initdb/base backup fills it.
install -d -o postgres -g postgres -m 0755 /postgres/data/16
install -d -o postgres -g postgres -m 0700 /postgres/data/16/maruf
install -d -o postgres -g postgres -m 0700 /postgres/pgbackup/maruf/archive
install -d -o postgres -g postgres -m 0755 /etc/patroni /var/run/postgresql /var/log/patroni
findmnt -n -o FSTYPE --target /postgres/data/16     # must NOT print tmpfs or ramfs
```

**Watchdog (self-fencing).** A partitioned primary stops feeding `/dev/watchdog` and the host is
rebooted instead of accepting writes. Skip this block only if you also delete the `watchdog:`
section from `patroni.yml` (the Ansible switch is `patroni_watchdog: false`).

```bash
modprobe softdog
echo softdog > /etc/modules-load.d/softdog.conf
cat > /etc/udev/rules.d/99-watchdog.rules <<'EOF'
KERNEL=="watchdog*", OWNER="postgres", GROUP="postgres", MODE="0600"
EOF
udevadm control --reload-rules && udevadm trigger
chown postgres:postgres /dev/watchdog; chmod 600 /dev/watchdog
ls -l /dev/watchdog
```

Now `/etc/patroni/patroni.yml` (mode `0600`, owner `postgres`). Only three lines differ per node:
`name`, `restapi.connect_address`, `postgresql.connect_address`. Keep the `# BEGIN/END ANSIBLE
MANAGED BLOCK` lines: they are what lets playbook 10 manage this file later without appending a
second copy (and they are harmless to Patroni).

```bash
cat > /etc/patroni/patroni.yml <<'EOF'
# BEGIN ANSIBLE MANAGED BLOCK
namespace: /percona_lab
scope: maruf
name: db1                                    # <- per node

restapi:
    listen: 0.0.0.0:8008
    connect_address: 192.168.122.150:8008    # <- per node

etcd3:
    hosts: 192.168.122.150:2379,192.168.122.151:2379,192.168.122.152:2379

watchdog:
    mode: automatic
    device: /dev/watchdog
    safety_margin: 5

# Patroni reads `bootstrap:` ONLY when it initialises a new cluster. On a running cluster
# change these with `patronictl edit-config` (see Part B).
bootstrap:
  dcs:
      ttl: 20
      loop_wait: 5
      retry_timeout: 5
      maximum_lag_on_failover: 1048576
      synchronous_mode: quorum
      synchronous_node_count: 1
      failsafe_mode: true

      postgresql:
          use_pg_rewind: true
          use_slots: true
          primary_start_timeout: 60
          parameters:
              # --- hardware-sized (Phase 3a) ---
              max_connections: 100
              max_worker_processes: 8
              shared_buffers: "4096MB"
              effective_cache_size: "10649MB"
              work_mem: "68MB"
              maintenance_work_mem: "819MB"
              wal_buffers: "64MB"
              max_parallel_workers: 2
              max_parallel_workers_per_gather: 1
              max_parallel_maintenance_workers: 2
              autovacuum_max_workers: 3
              random_page_cost: 1.1
              effective_io_concurrency: 200
              max_wal_size: "50GB"
              min_wal_size: "12GB"
              max_slot_wal_keep_size: "80GB"
              checkpoint_completion_target: 0.9
              jit: "on"
              huge_pages: "try"
              parallel_leader_participation: on
              # --- replication ---
              wal_level: replica
              hot_standby: "on"
              max_wal_senders: 10
              max_replication_slots: 20
              wal_log_hints: "on"
              wal_keep_size: "1GB"
              synchronous_commit: 'on'
              # --- logging ---
              logging_collector: 'on'
              log_destination: 'stderr'
              log_min_duration_statement: 1000
              log_checkpoints: on
              log_connections: on
              log_disconnections: on
              log_lock_waits: on
              log_temp_files: 0
              log_autovacuum_min_duration: 0
              # --- autovacuum ---
              autovacuum: 'on'
              autovacuum_naptime: 30s
              autovacuum_vacuum_threshold: 50
              autovacuum_analyze_threshold: 50
              autovacuum_vacuum_scale_factor: 0.1
              autovacuum_analyze_scale_factor: 0.05
              # --- archive: OFF until Phase 4 turns it on through the DCS ---
              archive_mode: "off"
              archive_timeout: 600s

  initdb:
    - encoding: UTF8
    - data-checksums

  pg_hba:
    - "local all all peer"
    - "host replication replicator 127.0.0.1/32 scram-sha-256"
    - "host replication replicator ::1/128 scram-sha-256"
    - "host replication replicator 192.168.122.0/24 scram-sha-256"
    - "host all all 192.168.122.0/24 scram-sha-256"

  users:
    admin:
      password: "CHANGE_ME_ADMIN_PASSWORD"
      options:
        - createrole
        - createdb
    percona:
      password: "CHANGE_ME_PERCONA_PASSWORD"
      options:
        - createrole
        - createdb

postgresql:
    cluster_name: "cluster_1"
    listen: 0.0.0.0:5432
    connect_address: 192.168.122.150:5432    # <- per node
    data_dir: /postgres/data/16/maruf
    bin_dir: /usr/lib/postgresql/16/bin
    pgpass: /tmp/pgpass0
    authentication:
        replication:
            username: "replicator"
            password: "CHANGE_ME_REPLICATOR_PASSWORD"
        superuser:
            username: postgres
            password: "CHANGE_ME_POSTGRES_PASSWORD"
    parameters:
        unix_socket_directories: "/var/run/postgresql"
    create_replica_methods:
        - basebackup
    basebackup:
        checkpoint: 'fast'
tags:
    nofailover: false
    noloadbalance: false
    clonefrom: false
    nosync: false
# END ANSIBLE MANAGED BLOCK
EOF
chown postgres:postgres /etc/patroni/patroni.yml && chmod 0600 /etc/patroni/patroni.yml
```

The `# --- hardware-sized (Phase 3a) ---` lines carry the worked example's numbers (4 vCPU / 16 GB):
replace them with your own from Phase 3a, and use the same numbers in Phase 5's `dynamic_params.yml`.

Choices you can make here (each is a `variables.yaml` setting in the Ansible path):

| In `patroni.yml` | Default above | Variable | Notes |
|---|---|---|---|
| `ttl` / `loop_wait` / `retry_timeout` | 20 / 5 / 5 | `patroni_ttl`, `patroni_loop_wait`, `patroni_retry_timeout` | must satisfy `loop_wait + 2·retry_timeout ≤ ttl` (Patroni demotes the leader spuriously otherwise); network-dependent, not hardware-scaled |
| `synchronous_mode` | `quorum` | `patroni_synchronous_mode` | `true` = one named sync standby; `false` = async (loses the durability guarantee); add `synchronous_mode_strict: true` to block writes when no standby is available |
| `failsafe_mode` | `true` | `patroni_failsafe_mode` | primary survives an etcd outage while it can still reach the other members |
| `primary_start_timeout` | 60 | `patroni_primary_start_timeout` | |
| `pg_hba` subnet | 192.168.122.0/24 | `pg_hba_subnets` | one pair of lines (`replication replicator …` and `all all …`) per subnet |

Optional extras the template can add (all off by default): `restapi.authentication`
(`patroni_restapi_auth`), `restapi.allowlist`, TLS (Phase 8), `bootstrap.dcs.synchronous_mode_strict`.

### 3c. Start order and the systemd unit

```bash
# Patroni waits for etcd before starting (a reboot never leaves it stuck "gave up on DCS")
cat > /usr/local/sbin/wait_for_etcd.sh <<'EOF'
#!/bin/bash
# Wait until at least one etcd endpoint accepts connections before
# starting Patroni. Dependency-free TCP probe (no etcdctl/curl needed).
ENDPOINTS="$1"
[ -z "$ENDPOINTS" ] && ENDPOINTS="192.168.122.150:2379,192.168.122.151:2379,192.168.122.152:2379"
TIMEOUT=90

wait_for_etcd() {
  local ep host port
  for ep in $(echo "$ENDPOINTS" | tr ',' ' '); do
    host="${ep%:*}"
    port="${ep##*:}"
    if timeout 2 bash -c "</dev/tcp/$host/$port" 2>/dev/null; then
      return 0
    fi
  done
  return 1
}

for i in $(seq 1 "$TIMEOUT"); do
  if wait_for_etcd; then
    echo "$(date): etcd reachable via $ENDPOINTS after ${i}s"
    exit 0
  fi
  sleep 1
done

echo "ERROR: etcd not reachable after ${TIMEOUT}s (endpoints: $ENDPOINTS)" >&2
exit 1
EOF
chmod 0755 /usr/local/sbin/wait_for_etcd.sh
```

Patroni unit. **Debian:** `ExecStart=/bin/patroni …`; **RHEL:** `/usr/bin/patroni`. `Requires=etcd.service`
is there because etcd is co-located: **restarting etcd on a DB node therefore restarts Patroni and
PostgreSQL on it.** Drop that one line if etcd runs on dedicated witness hosts.

```bash
cat > /etc/systemd/system/patroni.service <<'EOF'
[Unit]
Description=Runners to orchestrate a high-availability PostgreSQL
After=syslog.target network-online.target etcd.service
Wants=network-online.target
Requires=etcd.service

[Service]
Type=simple
User=postgres
Group=postgres
ExecStartPre=/usr/local/sbin/wait_for_etcd.sh
ExecStart=/bin/patroni /etc/patroni/patroni.yml
ExecReload=/bin/kill -s HUP $MAINPID
KillMode=process
TimeoutSec=30
Restart=on-failure
RestartSec=15s
# Never let systemd give up on Patroni - it must retry forever
StartLimitIntervalSec=0

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload

# Make sure nothing else holds :5432 (Debian: a package-created cluster; Phase 1 disabled it)
ss -ltn 'sport = :5432'                      # must print nothing yet
patroni --validate-config /etc/patroni/patroni.yml
```

**Start the first node alone, then the others.** If a replica started before any leader existed it
would try to initialise too; the leader key in etcd prevents a real split brain, but the order is
cleaner.

```bash
# db1 only
systemctl enable --now patroni
sleep 10
patronictl -c /etc/patroni/patroni.yml list        # db1 must become Leader before you go on

# then db2, then db3 (each takes a base backup from db1: allow a minute or two)
systemctl enable --now patroni
patronictl -c /etc/patroni/patroni.yml list        # Leader + two replicas, lag 0

# a shorthand for the rest of this document (put it in ~/.bashrc too)
cat > /etc/profile.d/patroni-alias.sh <<'EOF'
alias patronictl='patronictl -c /etc/patroni/patroni.yml'
EOF
pctl() { patronictl -c /etc/patroni/patroni.yml "$@"; }
```

With `synchronous_mode: quorum` the replicas list as `Quorum Standby` once Patroni has set
`synchronous_standby_names`; allow a few seconds after they stream.

---

## Phase 4 — pgBackRest (playbook 04)

Backups go through the `db-backup` host over SSH. **Archiving is switched on last**, through the
DCS (it is off in `patroni.yml`).

```bash
# Repository host (db-backup)
install -d -o postgres -g postgres -m 0750 /postgres/pgbackup /var/spool/pgbackrest
# DB nodes: only the spool directory
install -d -o postgres -g postgres -m 0750 /var/spool/pgbackrest
```

### 4.1 Repository host configuration (db-backup)

`/etc/pgbackrest.conf`, owner `postgres`, mode `0640`. **Debian** `pgN-path` shown; RHEL uses
`/var/lib/pgsql/16/data/maruf`. Retention defaults: 2 full, 7 differential. Async archiving keeps
WAL pushes off the commit path — but once `archive-push-queue-max` is reached pgBackRest **drops
WAL (a PITR gap)**, so alert on the spool size well before that.

```bash
cat > /etc/pgbackrest.conf <<'EOF'
[global]
repo1-path=/postgres/pgbackup
repo1-retention-full=2
repo1-retention-diff=7
repo1-retention-archive-type=full

process-max=2
log-level-console=info
log-level-file=info
start-fast=y
delta=y
backup-standby=y
protocol-timeout=30
archive-async=y
spool-path=/var/spool/pgbackrest
archive-push-queue-max=200GB

[maruf]
pg1-host=db1
pg1-host-user=postgres
pg1-port=5432
pg1-path=/postgres/data/16/maruf
pg1-socket-path=/var/run/postgresql
pg2-host=db2
pg2-host-user=postgres
pg2-port=5432
pg2-path=/postgres/data/16/maruf
pg2-socket-path=/var/run/postgresql
pg3-host=db3
pg3-host-user=postgres
pg3-port=5432
pg3-path=/postgres/data/16/maruf
pg3-socket-path=/var/run/postgresql
EOF
chown postgres:postgres /etc/pgbackrest.conf && chmod 0640 /etc/pgbackrest.conf
```

`process-max` is `max(floor(H/4), 2)` of that host (Phase 3a). Optional: encryption
(`repo1-cipher-type=aes-256-cbc` + `repo1-cipher-pass`, on **both** sides, secret from a vault) and
an offsite second repository (`repo2-type=s3`, `repo2-s3-*`, `repo2-retention-full=4`).

### 4.2 DB-node configuration (db1, db2, db3)

```bash
cat > /etc/pgbackrest.conf <<'EOF'
[global]
repo1-host=db-backup
repo1-host-user=postgres

process-max=2
log-level-console=info
log-level-file=debug
protocol-timeout=30
archive-async=y
spool-path=/var/spool/pgbackrest
archive-push-queue-max=200GB

[maruf]
pg1-path=/postgres/data/16/maruf
EOF
chown postgres:postgres /etc/pgbackrest.conf && chmod 0640 /etc/pgbackrest.conf
```

### 4.3 SSH between the `postgres` users (both directions)

(The blocks of 4.3 share the shell variable `SSHD`; run them in one shell session per node.)

```bash
# On EVERY node (db1, db2, db3, db-backup) as root
SSHD=/var/lib/postgresql/.ssh                     # RHEL: /var/lib/pgsql/.ssh
install -d -o postgres -g postgres -m 0700 $SSHD
[ -f $SSHD/id_rsa ] || sudo -u postgres ssh-keygen -t rsa -b 4096 -f $SSHD/id_rsa -N ""
touch $SSHD/authorized_keys && chown postgres:postgres $SSHD/authorized_keys && chmod 0600 $SSHD/authorized_keys
cat $SSHD/id_rsa.pub
```

Authorise keys:

- Append **db-backup's** `id_rsa.pub` to `authorized_keys` on **db1, db2, db3**.
- Append **db1, db2, db3's** `id_rsa.pub` to `authorized_keys` on **db-backup**.

Then stop SSH from prompting or hanging (pgBackRest's internal `ssh` has no host-key control):

```bash
# On each DB node: trust db-backup's host key and bound the connection
sudo -u postgres ssh-keyscan -t rsa,ecdsa,ed25519 db-backup >> $SSHD/known_hosts
cat > $SSHD/config <<'EOF'
Host db-backup
    HostName db-backup
    ConnectTimeout 10
    ServerAliveInterval 10
    ServerAliveCountMax 3
    BatchMode yes
    StrictHostKeyChecking accept-new
    UserKnownHostsFile ~/.ssh/known_hosts

Host *
    StrictHostKeyChecking accept-new
    UserKnownHostsFile ~/.ssh/known_hosts
EOF

# On db-backup: trust the three DB nodes and bound the connections
for h in db1 db2 db3; do sudo -u postgres ssh-keyscan -t rsa,ecdsa,ed25519 $h >> $SSHD/known_hosts; done
cat > $SSHD/config <<'EOF'
Host *
    ConnectTimeout 10
    ServerAliveInterval 10
    ServerAliveCountMax 3
    BatchMode yes
    StrictHostKeyChecking accept-new
    UserKnownHostsFile ~/.ssh/known_hosts
EOF

# On every node
chown postgres:postgres $SSHD/known_hosts $SSHD/config && chmod 0600 $SSHD/known_hosts $SSHD/config
restorecon -Rv $SSHD            # RHEL only: SELinux must label ~/.ssh as ssh_home_t

# Prove it, both ways, before going on
sudo -u postgres ssh db-backup true          # from each DB node
sudo -u postgres ssh db1 true                # from db-backup (and db2, db3)
```

On RHEL the package ships a `pgbackrest.service` (the TLS server daemon, unused here: this stack
archives over SSH). Mask it so it can never start: `systemctl disable --now pgbackrest; systemctl
mask pgbackrest`. Debian ships no such unit.

### 4.4 Turn archiving on (once, on any DB node)

```bash
pctl edit-config \
  -s postgresql.parameters.archive_mode=on \
  -s postgresql.parameters.archive_command="pgbackrest --stanza=maruf archive-push /postgres/data/16/maruf/pg_wal/%f" \
  -s postgresql.recovery_conf.restore_command="timeout 60 pgbackrest --config=/etc/pgbackrest.conf --stanza=maruf archive-get %f %p" \
  --force
pctl list         # every member now shows "Pending restart" (archive_mode off -> on needs a restart)
```

`archive_mode` needs a restart; `archive_command` / `restore_command` only a reload.

- **Fresh, empty cluster (what the playbook does):** `pctl restart maruf --force` restarts all
  members together. Acceptable only because nothing is using the cluster yet.
- **Anything that has traffic:** never restart everything at once. Restart each replica
  (`pctl restart maruf db2 --force`, wait for `streaming`, then `db3`), then
  `pctl switchover maruf --leader <leader> --candidate <sync standby> --force`, then restart the
  former leader. (The playbook's all-at-once restart is a known issue, left unchanged on purpose.)

```bash
# confirm on the leader
sudo -u postgres psql -qAt -c 'SHOW archive_mode' -c 'SHOW archive_command'
```

### 4.5 Stanza, first full backup, check (db-backup)

```bash
sudo -iu postgres pgbackrest --stanza=maruf stanza-upgrade || true   # no-op on a new stanza; fails harmlessly if none exists
sudo -iu postgres pgbackrest --stanza=maruf stanza-create
sudo -iu postgres pgbackrest --stanza=maruf --type=full backup
sudo -iu postgres pgbackrest --stanza=maruf check                    # must pass; retry for a minute if the first archive push lags
sudo -iu postgres pgbackrest --stanza=maruf info
```

### 4.6 Scheduled backups (db-backup) — systemd timers

```bash
for t in full diff; do
cat > /etc/systemd/system/pgbackrest-$t.service <<EOF
[Unit]
Description=pgBackRest ${t^} backup (maruf)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=postgres
ExecStart=/usr/bin/pgbackrest --stanza=maruf --type=$t backup
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
EOF
done

cat > /etc/systemd/system/pgbackrest-full.timer <<'EOF'
[Unit]
Description=Schedule pgBackRest full backups (maruf)

[Timer]
OnCalendar=Sun *-*-* 02:00:00
Persistent=true
RandomizedDelaySec=600

[Install]
WantedBy=timers.target
EOF
cat > /etc/systemd/system/pgbackrest-diff.timer <<'EOF'
[Unit]
Description=Schedule pgBackRest diff backups (maruf)

[Timer]
OnCalendar=*-*-* 02:30:00
Persistent=true
RandomizedDelaySec=600

[Install]
WantedBy=timers.target
EOF
cat > /etc/systemd/system/pgbackrest-check.service <<'EOF'
[Unit]
Description=pgBackRest archive-chain check (maruf)

[Service]
Type=oneshot
User=postgres
ExecStart=/usr/bin/pgbackrest --stanza=maruf check
EOF
cat > /etc/systemd/system/pgbackrest-check.timer <<'EOF'
[Unit]
Description=Schedule the pgBackRest archive-chain check

[Timer]
OnCalendar=Mon *-*-* 03:00:00
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now pgbackrest-full.timer pgbackrest-diff.timer pgbackrest-check.timer
```

---

## Phase 5 — Kernel settings and DCS parameters (playbook 07)

On every **DB node**, from the Phase 3a numbers (this node's own values for the kernel):

```bash
cat > /etc/sysctl.d/90-postgres.conf <<'EOF'
net.core.somaxconn = 4096
vm.dirty_background_bytes = 67108864
vm.dirty_bytes = 268435456
vm.nr_hugepages = 2420
vm.swappiness = 1
EOF
sysctl -p /etc/sysctl.d/90-postgres.conf
grep -E '^(HugePages_Total|HugePages_Free)' /proc/meminfo
```

`huge_pages: try` means PostgreSQL uses the pages from its **next restart**; confirm the page count
is enough with `postgres -C shared_memory_size_in_huge_pages -D <data_dir>` before ever setting it
to `on`.

Then make sure the live DCS holds the sized values. On a fresh build they are already there
(`patroni.yml` carried them into `bootstrap`), so this only matters after you change hardware or
inputs. Write the sized block as `/etc/patroni/dynamic_params.yml` (owner `postgres`, `0640`) and
compare it with `pctl show-config` before applying:

```bash
cat > /etc/patroni/dynamic_params.yml <<'EOF'
postgresql:
  parameters:
    max_connections: 100
    max_worker_processes: 8
    shared_buffers: "4096MB"
    effective_cache_size: "10649MB"
    work_mem: "68MB"
    maintenance_work_mem: "819MB"
    wal_buffers: "64MB"
    max_parallel_workers: 2
    max_parallel_workers_per_gather: 1
    max_parallel_maintenance_workers: 2
    autovacuum_max_workers: 3
    random_page_cost: 1.1
    effective_io_concurrency: 200
    max_wal_size: "50GB"
    min_wal_size: "12GB"
    max_slot_wal_keep_size: "80GB"
    checkpoint_completion_target: 0.9
    jit: "on"
    huge_pages: "try"
EOF
chown postgres:postgres /etc/patroni/dynamic_params.yml; chmod 0640 /etc/patroni/dynamic_params.yml

pctl show-config                                                           # compare
pctl edit-config --apply /etc/patroni/dynamic_params.yml --force           # only if they differ
pctl list                                                                  # "Pending restart" = restart that node (Part B.1)
```

Restart-pending parameters (`shared_buffers`, `max_connections`, `max_worker_processes`,
`autovacuum_max_workers`, `huge_pages`) are applied one node at a time, replicas first, then a
switchover, then the old leader — never all at once.

---

## Phase 6 — Access layer: PgBouncer + HAProxy + keepalived (DB nodes) — playbook 09

Client → VIP → **HAProxy** (`:5000` writes, `:5001` reads, `:5002` session) → **PgBouncer**
(`:6432` transaction pool, `:6433` session pool) → local PostgreSQL. HAProxy health-checks every
node's Patroni REST API once a second; keepalived floats the VIP on **HAProxy's** health,
deliberately not on database leadership. These ports are a contract; do not renumber them.

### 6.1 The PgBouncer auth query (on the **leader** only; it replicates)

PgBouncer has no password file: it asks PostgreSQL through a `SECURITY DEFINER` function.

```bash
pctl list | grep Leader        # which node? run the rest of 6.1 there
cat > /tmp/pgbouncer_auth.sql <<'EOF'
DO $body$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pgbouncer_auth') THEN
    CREATE ROLE pgbouncer_auth LOGIN PASSWORD 'CHANGE_ME_PGBOUNCER_AUTH_PASSWORD';
  ELSE
    ALTER ROLE pgbouncer_auth WITH LOGIN PASSWORD 'CHANGE_ME_PGBOUNCER_AUTH_PASSWORD';
  END IF;
END
$body$;
CREATE SCHEMA IF NOT EXISTS pgbouncer;
CREATE OR REPLACE FUNCTION pgbouncer.get_auth(p_user text)
RETURNS TABLE(usename name, passwd text)
LANGUAGE sql SECURITY DEFINER AS
$$ SELECT usename, passwd FROM pg_catalog.pg_shadow WHERE usename = p_user $$;
REVOKE ALL ON FUNCTION pgbouncer.get_auth(text) FROM PUBLIC;
REVOKE ALL ON SCHEMA pgbouncer FROM PUBLIC;
GRANT USAGE ON SCHEMA pgbouncer TO pgbouncer_auth;
GRANT EXECUTE ON FUNCTION pgbouncer.get_auth(text) TO pgbouncer_auth;
EOF
chown postgres:postgres /tmp/pgbouncer_auth.sql; chmod 0600 /tmp/pgbouncer_auth.sql   # it holds a password
su - postgres -c "psql -f /tmp/pgbouncer_auth.sql"      # RHEL: /usr/pgsql-16/bin/psql
rm -f /tmp/pgbouncer_auth.sql
```

### 6.2 Install (all DB nodes)

PgBouncer **must be ≥ 1.19** (for `[peers]`) and **outside 1.21.0–1.26.0** (CVE-2026-107348); the
version gate in 6.8 enforces both. Debian 12 ships 1.18, so Debian takes PgBouncer from PGDG:

```bash
# Debian / Ubuntu
wget -qO - https://www.postgresql.org/media/keys/ACCC4CF8.asc | gpg --dearmor | tee /usr/share/keyrings/pgdg.gpg >/dev/null
test -s /usr/share/keyrings/pgdg.gpg                     # must be non-empty
echo "deb [signed-by=/usr/share/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" \
  > /etc/apt/sources.list.d/pgdg.list
apt-get update
apt-get install -y pgbouncer haproxy keepalived

# RHEL: the playbook adds no repository for PgBouncer; it comes from whichever enabled repo
# provides `pgbouncer` (EPEL is enabled in Phase 1). Check the version before relying on it.
dnf install -y pgbouncer haproxy keepalived

# The package starts a default PgBouncer; our fleet replaces it
systemctl disable --now pgbouncer
```

### 6.3 Directories and credentials

```bash
install -d -o postgres -g postgres -m 0750 /etc/pgbouncer /run/pgbouncer
cat > /etc/pgbouncer/userlist.txt <<'EOF'
"pgbouncer_auth" "CHANGE_ME_PGBOUNCER_AUTH_PASSWORD"
EOF
chown postgres:postgres /etc/pgbouncer/userlist.txt && chmod 0600 /etc/pgbouncer/userlist.txt
```

### 6.4 The PgBouncer fleet

Two fleets — `txn` (port 6432, transaction pooling) and `sess` (port 6433, session pooling) — each
with `N` peered `SO_REUSEPORT` instances, where `N` = `clamp(floor(H/8), 1, 4)` for the host
(Phase 3a; **1** for the example). Every budget is **per instance**. Instances are named
`<fleet>-<id>` and get their own socket directory, config and systemd unit.

Set the values from Phase 3a and generate the files (one loop covers any `N`). The blocks of 6.4
share the shell variables set here (`PGB_INSTANCES` …), so run all of 6.4 in **one shell session**:

```bash
PGB_INSTANCES=1; POOL=4; RESERVE=2; MAX_CLIENT_CONN=5000      # Phase 3a values for THIS host
OUT=${OUT:-/etc/pgbouncer}
for spec in txn:6432:transaction sess:6433:session; do
  IFS=: read -r fleet port mode <<<"$spec"
  for id in $(seq 1 "$PGB_INSTANCES"); do
    {
      cat <<EOF
[databases]
* = host=/var/run/postgresql port=5432

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = $port
so_reuseport = 1
peer_id = $id
unix_socket_dir = /run/pgbouncer/$fleet-$id
pidfile = /run/pgbouncer/$fleet-$id/pgbouncer.pid
syslog = 1
syslog_facility = daemon

auth_type = scram-sha-256
auth_file = /etc/pgbouncer/userlist.txt
auth_user = pgbouncer_auth
auth_dbname = postgres
auth_query = SELECT usename, passwd FROM pgbouncer.get_auth(\$1)
admin_users = postgres

pool_mode = $mode
max_client_conn = $MAX_CLIENT_CONN
default_pool_size = $POOL
reserve_pool_size = $RESERVE
reserve_pool_timeout = 3
max_db_connections = $((POOL + RESERVE))

max_packet_size = 268435456
client_login_timeout = 15
query_wait_timeout = 10

server_idle_timeout = 300
server_lifetime = 3600

[peers]
EOF
      for sib in $(seq 1 "$PGB_INSTANCES"); do
        [ "$sib" = "$id" ] || echo "$sib = host=/run/pgbouncer/$fleet-$sib"
      done
    } > "$OUT/pgbouncer-$fleet-$id.ini"
  done
done
```

Then ownership, runtime directories, and the unit file:

```bash
chown postgres:postgres /etc/pgbouncer/pgbouncer-*.ini && chmod 0640 /etc/pgbouncer/pgbouncer-*.ini
for fleet in txn sess; do for id in $(seq 1 "$PGB_INSTANCES"); do
  install -d -o postgres -g postgres -m 0700 /run/pgbouncer/$fleet-$id
done; done
```

What these settings do, since a typo here fails closed at login: `auth_query` +
`auth_user`/`auth_dbname` are how clients are authenticated against PostgreSQL;
`[peers]` forwards cancel requests to the instance that owns the connection (needed because
`so_reuseport` spreads accepts across instances); `max_packet_size` caps one query/row at 256 MB
(the default is 2 GB, effectively unlimited); **`ignore_startup_parameters` is deliberately not
set** — it is a precondition of CVE-2026-107348. Do not add it.

```bash
cat > /etc/systemd/system/pgbouncer@.service <<'EOF'
[Unit]
Description=PgBouncer pooler instance %i (roadmap R1)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=postgres
Group=postgres
RuntimeDirectory=pgbouncer/%i
ExecStartPre=/usr/bin/install -d -o postgres -g postgres -m 700 /run/pgbouncer/%i
ExecStart=/usr/sbin/pgbouncer /etc/pgbouncer/pgbouncer-%i.ini
ExecReload=/bin/kill -s HUP $MAINPID
Restart=always
RestartSec=2
MemoryHigh=384M
MemoryMax=512M
LimitNOFILE=6040
NoNewPrivileges=true
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
for fleet in txn sess; do for id in $(seq 1 "$PGB_INSTANCES"); do
  systemctl enable --now pgbouncer@$fleet-$id
done; done
```

`RuntimeDirectory=pgbouncer/%i` is load-bearing: `/run` is tmpfs, so after any reboot
`/run/pgbouncer` is gone, and a non-root `ExecStartPre` cannot recreate it (the fleet once crash-looped
5832 times for exactly this reason). RHEL: `ExecStart=/usr/bin/pgbouncer …`. `LimitNOFILE` is the
Phase 3a value. Memory caps are blast-radius control: an OOM-killed pooler restarts alone.

### 6.5 HAProxy

`/etc/haproxy/haproxy.cfg`, owner `haproxy:haproxy`, mode `0640`. The three listeners all use
`inter 1s fall 2 rise 2` and drop existing sessions the moment a node is marked down. `:5001`
includes the primary (`/read-only`); its async staleness is unbounded, so latency-sensitive reads
belong on `:5000`.

```bash
cat > /etc/haproxy/haproxy.cfg <<'EOF'
global
  maxconn 104857
  log stdout format raw local0 info
  stats socket /run/haproxy/admin.sock mode 660 level admin

defaults
  mode tcp
  log global
  option tcpka
  timeout connect 3s
  timeout client 30m
  timeout server 30m

# 5000: WRITES - primary only.
listen pg_primary
  bind *:5000
  option httpchk GET /primary
  http-check expect status 200
  default-server inter 1s fall 2 rise 2 on-marked-down shutdown-sessions port 8008
  server db1 192.168.122.150:6432 check
  server db2 192.168.122.151:6432 check
  server db3 192.168.122.152:6432 check

# 5001: READS from ALL 3 nodes - /read-only includes the primary.
listen pg_readonly
  bind *:5001
  balance roundrobin
  option httpchk GET /read-only
  http-check expect status 200
  default-server inter 1s fall 2 rise 2 on-marked-down shutdown-sessions port 8008
  server db1 192.168.122.150:6432 check
  server db2 192.168.122.151:6432 check
  server db3 192.168.122.152:6432 check

# 5002: session-mode pool (SET, advisory locks, LISTEN, temp tables).
listen pg_session
  bind *:5002
  option httpchk GET /primary
  http-check expect status 200
  default-server inter 1s fall 2 rise 2 on-marked-down shutdown-sessions port 8008
  server db1 192.168.122.150:6433 check
  server db2 192.168.122.151:6433 check
  server db3 192.168.122.152:6433 check
EOF
chown haproxy:haproxy /etc/haproxy/haproxy.cfg && chmod 0640 /etc/haproxy/haproxy.cfg
```

`maxconn` is the Phase 3a HAProxy value for this host. With Patroni REST TLS (Phase 8) change each
`default-server` line to `… shutdown-sessions check-ssl ca-file /etc/patroni/tls/ca.crt port 8008`.

```bash
mkdir -p /etc/systemd/system/haproxy.service.d
cat > /etc/systemd/system/haproxy.service.d/override.conf <<'EOF'
[Service]
Restart=always
RestartSec=2
MemoryHigh=512M
MemoryMax=768M
NoNewPrivileges=true
EOF
systemctl daemon-reload
haproxy -c -f /etc/haproxy/haproxy.cfg
systemctl enable --now haproxy
systemctl restart haproxy          # the package autostarts HAProxy on its stock config; make sure OURS is loaded
ss -ltn 'sport = :5000'            # must listen
```

> The playbook restarts HAProxy **only if `:5000` is not listening** — "state, not event": a
> package-autostarted HAProxy on the stock config reports `active` while serving none of the port
> contract, and a re-run that sees an unchanged `haproxy.cfg` would never fix it.

### 6.6 keepalived (the VIP)

The VRRP password is generated once and must be **identical on all three nodes** (copy it from
`db1`'s file to the others); keepalived uses at most 8 characters of it. Priority is
`100 − 10 × (position in [pg_nodes])`: db1 100, db2 90, db3 80. **Pin each node's priority and
never renumber it** — a positional priority shifts if you reorder or replace hosts and the VIP moves.
`interface` is the NIC that carries the default route (`enp1s0`, `ens3`, … on many VMs — the block
below says `eth0`, so edit that line to the `$IFACE` you print first).
`virtual_router_id` (Ansible: `keepalived_virtual_router_id`, default 51) must be **unique on the L2
segment**: another VRRP group with the same id and a different password makes every node log
`received an invalid passwd!` forever (seen in the lab, where a second cluster shared the /24). Look
first with `tcpdump -nn -i $IFACE proto 112` and pick a free id (1-255) if you see adverts.

```bash
openssl rand -hex 4            # once, on db1: 8 characters -> use as auth_pass on all three
IFACE=$(ip -4 route show default | awk '{print $5; exit}'); echo $IFACE

cat > /etc/keepalived/keepalived.conf <<'EOF'
vrrp_script chk_haproxy {
    script "/usr/bin/pgrep -x haproxy"
    interval 2
    fall 2
    rise 2
}
vrrp_instance VI_PG {
    state BACKUP
    interface eth0
    virtual_router_id 51
    priority 100
    advert_int 1
    authentication {
        auth_type PASS
        auth_pass a1b2c3d4
    }
    virtual_ipaddress {
        192.168.122.201/24
    }
    track_script {
        chk_haproxy
    }
}
EOF
chmod 0640 /etc/keepalived/keepalived.conf
systemctl enable --now keepalived
```

Per node: `priority` (100/90/80) and, if different, `interface`. Everything else is identical.
All nodes are `state BACKUP`; the highest priority that is healthy wins the VIP.

### 6.7 Verify the access layer (every DB node)

```bash
systemctl is-active haproxy keepalived pgbouncer@txn-1 pgbouncer@sess-1      # all "active"
ss -lnt | grep -E ':(5000|5001|5002|6432|6433) '                              # all five listen

# PgBouncer answering, every instance
for p in 6432 6433; do pg_isready -h 127.0.0.1 -p $p -t 3; done

# version gate: >= 1.19 and NOT in 1.21.0-1.26.0
v=$(pgbouncer --version | awk 'NR==1{print $2}'); echo "pgbouncer $v"
newest() { printf '%s\n%s\n' "$1" "$2" | sort -V | tail -1; }
[ "$(newest 1.19 "$v")" = "$v" ] || echo "FAIL: predates peering"
if [ "$(newest 1.21.0 "$v")" = "$v" ] && [ "$(newest "$v" 1.26.0)" = "1.26.0" ]; then echo "FAIL: CVE range, install 1.26.1 or newer"; fi

# the early-input limit is live
PGPASSWORD='CHANGE_ME_POSTGRES_PASSWORD' psql -h 127.0.0.1 -p 6432 -U postgres pgbouncer -qAt -c 'SHOW CONFIG' | grep '^max_packet_size|'
# expect: max_packet_size|268435456|...

# through the VIP (from any client host)
ip -4 addr | grep 192.168.122.201                   # on exactly one node
psql -h 192.168.122.201 -p 5000 -U postgres -d postgres -c 'SELECT pg_is_in_recovery()'    # f
psql -h 192.168.122.201 -p 5001 -U postgres -d postgres -c 'SELECT pg_is_in_recovery()'    # t or f, rotates
```

---

## Phase 7 — Self-heal and health monitor (DB nodes) — playbook 05

Two small programs, each run by a systemd timer on **every DB node**:

- **self-heal** (every 30 s): restarts a crashed/stopped/failed **local** Patroni member — *never
  the leader* (that would force a failover). It stands down while `/etc/patroni/maintenance.flag`
  is fresh (under 120 minutes), which is how planned maintenance keeps it from restarting a node
  you stopped on purpose.
- **cluster health monitor** (every 60 s): checks etcd quorum, a Patroni leader that actually
  accepts writes, the access-layer units and ports, the VIP, replication lag, `pg_wal` size and
  disk use; writes `/var/log/patroni/cluster_health.log`, optional Prometheus textfile metrics,
  and runs your alert command on CRITICAL.

The scripts are about 60 and 330 lines of bash and live **only** inside the playbook, so this
document does not copy them (a copy would drift). Extract them verbatim — no Ansible needed, just
Python with PyYAML (`python3-yaml`, installed in Phase 1):

```bash
cd <repo checkout>
python3 - <<'PY'
import yaml
tasks = yaml.safe_load(open('playbooks/05_Configure_Cluster_Health.yml'))[0]['tasks']
want = {'Deploy Patroni self-heal script': 'patroni_self_heal.sh.tmpl',
        'Deploy cluster health monitor script': 'cluster_health.sh.tmpl'}
for t in tasks:
    if t.get('name') in want:
        open(want[t['name']], 'w').write(t['ansible.builtin.copy']['content'])
PY
grep -n '{{' patroni_self_heal.sh.tmpl cluster_health.sh.tmpl      # every placeholder you must replace
```

Replace each `{{ … }}` with a literal (the `|` filter text goes with it), install as
`/usr/local/sbin/patroni_self_heal.sh` and `/usr/local/sbin/cluster_health.sh` (`0755`):

| Placeholder | Value for this build |
|---|---|
| `scope` | `maruf` |
| `data_dir` | `/postgres/data/16/maruf` (RHEL: `/var/lib/pgsql/16/data/maruf`) |
| `health_alert_command` | your alert command (message text arrives as `$1`), or empty |
| `health_max_lag_sec` / `health_max_wal_mb` / `health_disk_critical_pct` | `30` / `65536` / `90` |
| REST scheme | `http` (`https` with Patroni REST TLS) |
| `PATRONI_CURL_ARGS` | empty; `-u admin:<password> ` with REST auth; `--cacert /etc/patroni/tls/ca.crt` with REST TLS |
| `etcd_client_endpoints` | `http://192.168.122.150:2379,http://192.168.122.151:2379,http://192.168.122.152:2379` (`https://` with etcd TLS) |
| `etcdctl_tls_args` | empty; with etcd TLS `--cacert=/etc/etcd/tls/ca.crt --cert=/etc/etcd/tls/client.crt --key=/etc/etcd/tls/client.key` |
| `access_layer_vip` / VIP interface | `192.168.122.201` / the NIC from Phase 6.6 |
| access-layer services / ports | `haproxy keepalived pgbouncer@txn-1 pgbouncer@sess-1` / `5000 5001 5002 6432 6433` |
| `pmm_textfile_dir` | empty |

Units, timers and log rotation:

```bash
cat > /etc/systemd/system/patroni-self-heal.service <<'EOF'
[Unit]
Description=Auto-restart crashed local Patroni members (never the leader)
After=network-online.target patroni.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/patroni_self_heal.sh
EOF
cat > /etc/systemd/system/patroni-self-heal.timer <<'EOF'
[Unit]
Description=Periodically check for crashed Patroni members

[Timer]
OnBootSec=60
OnUnitActiveSec=30
Unit=patroni-self-heal.service

[Install]
WantedBy=timers.target
EOF
cat > /etc/systemd/system/cluster-health.service <<'EOF'
[Unit]
Description=Cluster health monitor (etcd, Patroni, access layer, VIP)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/cluster_health.sh
EOF
cat > /etc/systemd/system/cluster-health.timer <<'EOF'
[Unit]
Description=Periodically check cluster health

[Timer]
OnBootSec=90
OnUnitActiveSec=60
Unit=cluster-health.service

[Install]
WantedBy=timers.target
EOF
cat > /etc/logrotate.d/patroni-access <<'EOF'
/var/log/patroni/*.log {
    weekly
    rotate 8
    missingok
    notifempty
    compress
    delaycompress
    copytruncate
}
EOF
rm -f /etc/logrotate.d/patroni-pgpool          # legacy pgpool-era rotation file, if present
systemctl daemon-reload
systemctl enable --now patroni-self-heal.timer cluster-health.timer
/usr/local/sbin/cluster_health.sh; echo "rc=$?"; tail -3 /var/log/patroni/cluster_health.log   # RESULT OK, rc=0
```

Only Phase 6 being complete makes `RESULT OK` possible: the monitor fails CRITICAL on a missing
access-layer unit or port.

---

## Phase 8 — TLS (optional, before Phase 2)

Order on new hosts: **Phase 1 → this phase → Phase 2 and onward.** The DB-node certificates are
owned by the `postgres` user, which exists only once Phase 1 has installed the packages; and etcd
(Phase 2) must find its certificates already in place. TLS cannot be switched on later by any
playbook on a running plaintext cluster; by hand that is a planned migration, not something to
improvise.

Run the `openssl` steps on one **admin host** (not a DB node) and keep `ca.key` offline
afterwards — it can mint certificates for the whole cluster.

```bash
mkdir -p tls && chmod 0700 tls && cd tls

# Certificate authority (10 years)
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout ca.key -out ca.crt -subj "/CN=Patroni Lab Internal CA"

issue() {   # issue <file-prefix> <CN> <SAN or ""> <extendedKeyUsage>
  local p=$1 cn=$2 san=$3 eku=$4 args=()
  [ -n "$san" ] && args=(-addext "subjectAltName=$san")
  openssl req -newkey rsa:2048 -nodes -keyout "$p.key" -out "$p.csr" -subj "/CN=$cn" \
    "${args[@]}" -addext "basicConstraints=CA:FALSE" \
    -addext "keyUsage=digitalSignature,keyEncipherment" -addext "extendedKeyUsage=$eku"
  openssl x509 -req -in "$p.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -days 825 \
    -out "$p.crt" -copy_extensions copyall
  rm -f "$p.csr"
}

for spec in db1:192.168.122.150 db2:192.168.122.151 db3:192.168.122.152; do
  h=${spec%:*}; ip=${spec#*:}
  issue etcd-$h    $h "DNS:$h,IP:$ip" "serverAuth,clientAuth"     # etcd server + peer
  issue patroni-$h $h "DNS:$h,IP:$ip" "serverAuth"                # Patroni REST (and PostgreSQL, see below)
done
issue client patroni-etcd-client "" "clientAuth"                  # shared etcd client cert (Patroni, etcdctl, monitor)
```

Distribute (per node; `scp` them to the right place, then):

```bash
# every etcd node (the DB nodes, when etcd is co-located) — owner root
install -d -m 0755 /etc/etcd/tls
install -m 0644 ca.crt                /etc/etcd/tls/ca.crt
install -m 0644 etcd-$(hostname -s).crt /etc/etcd/tls/server.crt
install -m 0600 etcd-$(hostname -s).key /etc/etcd/tls/server.key
install -m 0644 etcd-$(hostname -s).crt /etc/etcd/tls/peer.crt      # same pair serves client and peer sockets
install -m 0600 etcd-$(hostname -s).key /etc/etcd/tls/peer.key

# every DB node — readable by the postgres user
install -d -o postgres -g postgres -m 0755 /etc/etcd/tls /etc/patroni/tls
install -o postgres -g postgres -m 0644 ca.crt     /etc/etcd/tls/ca.crt
install -o postgres -g postgres -m 0644 client.crt /etc/etcd/tls/client.crt
install -o postgres -g postgres -m 0600 client.key /etc/etcd/tls/client.key
install -o postgres -g postgres -m 0644 ca.crt                          /etc/patroni/tls/ca.crt
install -o postgres -g postgres -m 0644 patroni-$(hostname -s).crt      /etc/patroni/tls/server.pem
install -o postgres -g postgres -m 0600 patroni-$(hostname -s).key      /etc/patroni/tls/server.key
```

**Then switch TLS on** in the phases that follow (all of these together; a half-TLS cluster does
not work):

| Where | Change |
|---|---|
| etcd unit (Phase 2) | `https://` URLs + the TLS flags listed there |
| every `etcdctl` call and `etcd_client_endpoints` in Phase 7 | `https://` + `--cacert/--cert/--key` |
| `patroni.yml` `etcd3:` | add `protocol: https`, `cacert: /etc/etcd/tls/ca.crt`, `cert: /etc/etcd/tls/client.crt`, `key: /etc/etcd/tls/client.key` |
| `patroni.yml` `restapi:` | add `certfile: /etc/patroni/tls/server.pem`, `keyfile: /etc/patroni/tls/server.key`, `cafile: /etc/patroni/tls/ca.crt`, `verify_client: none` |
| `patroni.yml` `bootstrap.dcs.postgresql.parameters` | add `ssl: 'on'`, `ssl_cert_file: '/etc/patroni/tls/server.pem'`, `ssl_key_file: '/etc/patroni/tls/server.key'`, `ssl_ca_file: '/etc/patroni/tls/ca.crt'`, `ssl_min_protocol_version: 'TLSv1.2'` (without the file paths PostgreSQL looks for `server.crt` in the data directory and bootstrap dies) |
| `patroni.yml` `pg_hba` | change every `host` keyword to `hostssl` (the `local` line stays) |
| HAProxy (Phase 6.5) | `check-ssl ca-file /etc/patroni/tls/ca.crt` before `port 8008` |
| leader discovery by `curl` | `curl --cacert /etc/patroni/tls/ca.crt https://<ip>:8008/patroni` |

`verify_client: none` keeps HAProxy's plain health check working; `required` needs a load balancer
that presents a client certificate. Certificate **rotation** is Part B.8.

---

## Phase 9 — PMM monitoring (optional; disabled by policy)

`site.yml` has PMM commented out. The steps below are the previous manual procedure kept for
reference; if you enable it, compare against `playbooks/06_Install_Pmm_Monitoring.yml`, which was
not exercised in the lab runs. One thing to know before you start: the playbook edits `pg_hba.conf`
and `postgresql.conf` in the data directory directly for the `pmm` user and `pg_stat_monitor`, but
on a Patroni cluster those files are generated from the DCS — set `shared_preload_libraries` and
the `pg_hba` entry through `patronictl edit-config` instead, or Patroni will overwrite them.

**PMM Server** on the backup node (Docker; the image listens on 8443, map host 443):

```bash
# Debian: apt-get install -y docker.io      RHEL: dnf install -y docker-ce docker-ce-cli
systemctl enable --now docker
docker run -d --name pmm-server --restart always -p 443:8443 -v pmm-data:/srv perconalab/pmm-server:3
# after 2-3 minutes:
docker exec pmm-server change-admin-password <new-password>
# RHEL only, if the DB nodes cannot reach it: firewall-cmd --permanent --add-port=443/tcp && firewall-cmd --reload
```

**PMM Client** on each DB node:

```bash
percona-release enable pmm3-client release
apt-get install -y pmm-client            # RHEL: dnf install -y pmm-client percona-pg_stat_monitor16
                                         # (percona-pg-stat-monitor16 does not exist on Debian/Ubuntu: skip it)
pmm-admin config --server-insecure-tls --server-url=https://admin:<new-password>@192.168.122.153:443 --force
# a PostgreSQL user for PMM, created on the leader (it replicates):
#   CREATE USER pmm WITH SUPERUSER PASSWORD '<pmm-pg-password>';
pmm-admin add postgresql --username=pmm --password='<pmm-pg-password>' --skip-connection-check
pmm-admin status
```

---

## Verify the whole build

Run all of this before calling it done. It is what a clean `site.yml` run leaves behind.

```bash
# Patroni: one Leader, two Quorum/Sync Standby (or Replica) streaming, lag 0, no "Pending restart"
patronictl -c /etc/patroni/patroni.yml list
patronictl -c /etc/patroni/patroni.yml show-config | grep -E 'synchronous_mode|ttl|loop_wait|archive_mode'

# etcd: three healthy members
ETCDCTL_API=3 etcdctl --endpoints=$EP endpoint health --cluster

# Archiving and backups (from db-backup)
sudo -iu postgres pgbackrest --stanza=maruf check
sudo -iu postgres pgbackrest --stanza=maruf info                # at least one full backup, status ok
sudo -u postgres psql -qAt -c 'SELECT failed_count FROM pg_stat_archiver'    # on the leader: 0

# Access layer, every DB node
systemctl is-active haproxy keepalived pgbouncer@txn-1 pgbouncer@sess-1
ss -lnt | grep -E ':(5000|5001|5002|6432|6433) '

# Through the VIP
psql -h 192.168.122.201 -p 5000 -U postgres -d postgres -c 'SELECT pg_is_in_recovery()'   # f

# Monitor
/usr/local/sbin/cluster_health.sh; echo rc=$?                   # RESULT OK, rc=0
systemctl list-timers --no-pager | grep -E 'patroni-self-heal|cluster-health|pgbackrest'
```

Then rehearse the thing the cluster exists for, once, while nothing depends on it: a planned
switchover (Part B.2) with a client connected through `:5000`, and watch the VIP stay put while
leadership moves.

---

# Part B — Day-2 operations by hand

These are the by-hand equivalents of playbooks `10`–`18`. They carry the same rules the
playbooks enforce:

- **One node at a time, replicas first, the leader last, after a planned switchover.** Never
  restart the leader directly, and never restart all nodes at once.
- **Check the gate before you start and after each node** (B.0). The playbooks refuse to proceed
  when it fails; so should you. Do not loosen it to get a change through — find out why it fails.
- **`patroni.service` has `Requires=etcd.service`.** Stopping or restarting etcd on a DB node
  also stops or restarts Patroni and PostgreSQL on it. Plan etcd work node by node, replicas first.
- **`03` is bootstrap only.** Editing `patroni.yml`'s `bootstrap:` section changes nothing on a
  running cluster: dynamic settings live in the DCS (`patronictl edit-config`).
- **Hold the self-heal timer before you stop Patroni on purpose** (B.0) and release it after;
  otherwise Phase 7's timer restarts the node you stopped.
- Run these from an admin shell on a DB node, as `root`. Use `pctl` and `EP` from earlier
  (`pctl() { patronictl -c /etc/patroni/patroni.yml "$@"; }`,
  `EP=http://192.168.122.150:2379,http://192.168.122.151:2379,http://192.168.122.152:2379`;
  add the TLS flags to `etcdctl` on a TLS cluster).

Each section says which playbook it mirrors; read that playbook's header for the reasoning.

## B.0 — The health gate, and the maintenance flag

The gate (`roles/pg_cluster_facts`) is *go* only if **all** of these hold:

```bash
curl -s http://127.0.0.1:8008/cluster | jq -r \
  '.members[] | [.name, .role, .state, (.lag // "-"|tostring), (.pending_restart // false|tostring)] | @tsv'
ETCDCTL_API=3 etcdctl --endpoints=$EP endpoint health --cluster
```

1. Exactly the three expected members are listed, and there is a leader.
2. Every member's state is `running` (leader) or `streaming`.
3. Every replica's lag is at most 16 MiB (`16777216` bytes).
4. A `sync_standby` or `quorum_standby` exists (when `synchronous_mode` is on or `quorum`).
5. No member has `pending_restart` (except in a step whose very purpose is a restart).
6. A majority of etcd endpoints are healthy.

Holding the self-heal while you stop Patroni on purpose (every DB node you touch; the flag expires
by itself after 120 minutes so a forgotten one cannot disable self-heal for good):

```bash
echo "held by hand" > /etc/patroni/maintenance.flag      # before stopping Patroni
rm -f /etc/patroni/maintenance.flag                      # when the node is back and healthy
```

If you abandon a procedure half way, remove the flag on **every** DB node.

## B.1 — Change configuration (playbook 10)

**Reloadable local keys** (REST API, etcd hosts, watchdog, `pg_hba` rendering…): edit the file,
validate, reload — one node at a time. Keep the `# BEGIN/END ANSIBLE MANAGED BLOCK` lines.

```bash
cp -a /etc/patroni/patroni.yml /etc/patroni/patroni.yml.$(date +%s)         # backup
vi /etc/patroni/patroni.yml
patroni --validate-config /etc/patroni/patroni.yml     # on a RUNNING node exactly two findings are expected: "restapi.listen … / postgresql.listen … Port … is already in use" (this very node). Anything else is a real error.
pctl reload maruf db1 --force
```

If validation fails, restore the backup *before* reloading, and do not go on to the next node.

**Cluster-wide dynamic settings** (anything under `bootstrap.dcs`: TTLs, sync mode, PostgreSQL
parameters) live in the DCS; the `bootstrap:` block is read once. Change them with:

```bash
pctl show-config                                       # what the cluster really holds
pctl edit-config -s postgresql.parameters.work_mem=96MB --force      # one key
pctl edit-config --apply /etc/patroni/dcs_converge.yml --force       # or a YAML file of keys
```

Edit `patroni.yml`'s `bootstrap.dcs` block **too**, so a rebuild or a later playbook-10 run does not
revert it. Never change `archive_mode`, `archive_command` or `restore_command` this way — Phase 4
owns them. Keep `loop_wait + 2·retry_timeout ≤ ttl`.

**Parameters that need a restart** show as `Pending restart` in `pctl list`. Apply them as one
rolling restart:

```bash
pctl list                                                   # who is pending?
# replicas first, one at a time; B.0 gate between each
pctl restart maruf db2 --pending --force
pctl restart maruf db3 --pending --force
# then move leadership off the leader and restart it last
pctl switchover maruf --leader db1 --candidate db2 --force     # B.2
pctl restart maruf db1 --pending --force     # only if `pctl list` still shows it pending: the switchover
                                             # already restarted the old leader, which clears the flag
```

If you changed hardware or sizing inputs, redo Phase 3a / Phase 5 first.

## B.2 — Planned switchover (used by every rolling procedure)

Prefer a synchronous / quorum standby as the candidate so no acknowledged commit is at risk;
refuse to proceed if there is no candidate.

```bash
pctl list                                                     # note the Leader and the Sync/Quorum Standby
pctl switchover maruf --leader db1 --candidate db2 --force
until [ "$(curl -s -o /dev/null -w '%{http_code}' http://192.168.122.151:8008/primary)" = 200 ]; do sleep 2; done
pctl list                                                     # new leader, old one streaming
```

The VIP does **not** move (keepalived follows HAProxy, not the leader); HAProxy re-routes `:5000`
as soon as the new leader answers `/primary` (`inter 1s fall 2`). The *client-visible* write pause is
longer than that: the old leader is demoted (a clean shutdown) before the candidate promotes. On the
2 vCPU lab VMs a canary writer through `:5000` saw gaps of 7.8-8.9 s per planned switchover, with no
lost acknowledged write; size your client retry/timeout for several seconds, not two.

## B.3 — Rolling minor update (playbook 11)

PostgreSQL, Patroni and pgBackRest, then PgBouncer, HAProxy and keepalived, one node at a time,
the backup host last. Run the B.0 gate first.

For each DB node — **replicas first; the leader last, after B.2 has moved leadership away**:

```bash
# Debian: apt-get update && apt-get install -y --only-upgrade <pkgs>     RHEL: dnf upgrade -y <pkgs>
# packages: percona-postgresql-16 percona-postgresql-client-16 percona-patroni percona-pgbackrest
#           (RHEL: percona-postgresql16-server percona-postgresql16-contrib percona-patroni percona-pgbackrest)
echo "held by hand" > /etc/patroni/maintenance.flag
systemctl stop patroni
<upgrade the packages>
systemctl daemon-reload && systemctl start patroni
until curl -sf "http://127.0.0.1:8008/replica?lag=16777216" >/dev/null; do sleep 5; done    # healthy replica again
rm -f /etc/patroni/maintenance.flag
```

Then the access layer on that node, **one service at a time**, proving each is active:

```bash
# upgrade pgbouncer, then restart EVERY pgbouncer@ instance (sleep 2 between), re-check the CVE gate (6.7)
for u in $(systemctl list-units 'pgbouncer@*' --no-legend --plain | awk '{print $1}'); do systemctl restart $u; sleep 2; done
# upgrade haproxy; systemctl restart haproxy
# upgrade keepalived; systemctl restart keepalived
systemctl is-active haproxy keepalived pgbouncer@txn-1
```

Gate (B.0) after the node, before the next. Optional etcd update, one member at a time: upgrade
the package, `systemctl restart etcd` (this restarts Patroni + PostgreSQL there — do it only on a
node you have already prepared), and wait for `etcdctl endpoint health` on `127.0.0.1:2379`.
Finally upgrade `percona-pgbackrest` on db-backup. If a node fails to come back: start Patroni,
remove the flag, and stop — the other nodes were not touched.

## B.4 — Reinitialise one replica (playbook 12)

For a replica that diverged, fell behind past `max_slot_wal_keep_size`, or has bad data. Refuse the
leader and unknown members. It loads the primary with a base backup — do it off-peak.

```bash
pctl list                                  # confirm it is NOT the Leader
pctl reinit maruf db3 --force
# wait until it is "streaming" with a new start time, then the B.0 gate
```

## B.5 — Restore to a point in time (playbook 13) — DESTRUCTIVE

Everything committed after the target is **lost**; old data directories are kept aside (you need
the disk for both). Use for logical damage or total loss.

1. **Check the repository can serve it** (db-backup): `pgbackrest --stanza=maruf info` shows status
   `ok` and a backup that **finished before** your target time.
2. **Stop the cluster and clear its DCS state.** On every DB node: set the maintenance flag (B.0),
   `systemctl stop patroni`. Once: `ETCDCTL_API=3 etcdctl --endpoints=$EP del /percona_lab/maruf/ --prefix`.
   On every node: `mv /postgres/data/16/maruf /postgres/data/16/maruf.pre-restore-$(date +%s)`.
3. **Restore on one node (db1).** `install -d -o postgres -g postgres -m 0700 /postgres/data/16/maruf`,
   `cp -a /etc/patroni/patroni.yml /etc/patroni/patroni.yml.pre-pitr`, then add this directly under
   `bootstrap:` in `patroni.yml` (same two-space indent as `dcs:`; keep it only for the restore),
   quoted exactly:

   ```yaml
     method: pitr
     pitr:
       command: "pgbackrest --stanza=maruf --delta restore"
       keep_existing_recovery_conf: true
       no_params: true
       recovery_conf:
         recovery_target_time: "2026-12-10 10:00:00+00"
         recovery_target_action: "promote"
         restore_command: "pgbackrest --stanza=maruf archive-get %f \"%p\""
   ```

   (A full timestamp **with** time of day and UTC offset is required. For "end of archived WAL"
   use `recovery_target: "immediate"` instead of the time.) `systemctl start patroni` and wait —
   possibly a long time, RTO scales with data size — until `curl -s -o /dev/null -w '%{http_code}'
   http://127.0.0.1:8008/primary` returns `200`.
4. **Return to the normal config.** Remove the whole block you added (`method: pitr` and the whole
   `pitr:` mapping under it — nine lines; or restore the copy you took beforehand) from `patroni.yml`,
   `patroni --validate-config`, `pctl reload maruf db1 --force`.
5. **Rebuild the other nodes, one at a time:** `install -d -o postgres -g postgres -m 0700
   /postgres/data/16/maruf` (empty), `systemctl start patroni`, wait for a healthy replica (B.0).
6. **Put back what the wiped DCS lost.** Re-run the Phase 4.4 `edit-config -s …` archiving
   commands, and apply the `bootstrap.dcs` keys of `patroni.yml` (everything except
   `archive_mode`/`archive_command`/`restore_command`) with `edit-config --apply` (B.1).
7. **Roll the pending restart** so archiving takes effect (B.1: replicas, switchover, old leader).
   Release the maintenance flag on every node. Confirm `SHOW archive_mode` is `on` and
   `SELECT failed_count FROM pg_stat_archiver` is `0`.
8. **Take a fresh full backup** of the new timeline (db-backup): `pgbackrest --stanza=maruf --type=full backup`.

Delete the `*.pre-restore-*` directories yourself once you are satisfied. **Rehearse this
quarterly** and record the measured recovery time.

## B.6 — Replace a DB node (playbook 14)

The cluster is strictly three nodes, so "add" means "replace": same name, same IP. **Never replace
the leader** — switch over first (B.2). The rest of the cluster must be healthy except the node
being replaced.

1. **etcd member swap** (when etcd is co-located). From a healthy node:

   ```bash
   EPH=http://192.168.122.150:2379,http://192.168.122.151:2379        # the HEALTHY members only
   ETCDCTL_API=3 etcdctl --endpoints=$EPH endpoint health              # need a majority of ALL members up
   ETCDCTL_API=3 etcdctl --endpoints=$EPH member list                  # find the id of db3
   ETCDCTL_API=3 etcdctl --endpoints=$EPH member remove <id>
   ETCDCTL_API=3 etcdctl --endpoints=$EPH member add db3 --peer-urls=http://192.168.122.152:2380
   ```

   If quorum is already lost this does not apply — that needs an etcd snapshot restore.

   **Move etcd's raft leader off the member you are removing first** (lab-observed, B.7): removing
   the etcd leader leaves etcd without a leader for an election timeout (5-10 s on the conservative
   profile), the Patroni leader's loop stalls past its 15 s watchdog timeout and the host is reset
   (one such reset happened in the rehearsal, a 41 s write outage with no lost acknowledged write).
   Check with `etcdctl --endpoints=$EP endpoint status -w table` (column `IS LEADER`); if the
   member to remove leads, run `etcdctl --endpoints=<its client URL> move-leader <id of another
   member>` and re-check. The same applies to B.7.
2. **Provision only the new host**, never with a fresh-install flag on the others: Phase 1; Phase 2
   with `--initial-cluster-state existing` in the unit and an empty `/var/lib/etcd`; Phase 3 (same
   `name: db3`, empty data directory — Patroni takes a base backup); Phase 4 for this node
   (`pgbackrest.conf`, the 4.3 SSH steps **in both directions**: the new key into db-backup's
   `authorized_keys` *and* db-backup's public key into the new host's, remove the old host key from the
   **postgres** user's `known_hosts` on db-backup with `sudo -u postgres ssh-keygen -R db3 -f
   /var/lib/postgresql/.ssh/known_hosts` (a plain `ssh-keygen -R` as root edits root's file and the
   pgBackRest connection then fails with `REMOTE HOST IDENTIFICATION HAS CHANGED`), trust the new
   one); Phase 5's sysctl file for this node (the playbook-14 provisioning list leaves it out, so a
   replaced node would otherwise run without hugepages/dirty-page settings); Phase 6 using the
   **same VRRP `auth_pass` and `virtual_router_id` as the other nodes** and the same pinned priority
   (80); Phase 7. Do the Phase 2 fsync check, as the playbook does.
3. **Finish:** wait until `pctl list` shows it `streaming`, run the B.0 gate for the **whole**
   cluster, then `sudo -iu postgres pgbackrest --stanza=maruf check` on db-backup.

## B.7 — Replace an etcd member (playbook 15)

Refuses when quorum is already lost (that needs a snapshot restore) and when Patroni is unhealthy.
**Never remove a member while another is down.**

```bash
# 1. from a healthy node (EPH = the other members' endpoints, as in B.6)
ETCDCTL_API=3 etcdctl --endpoints=$EPH member remove <id of the old member>
ETCDCTL_API=3 etcdctl --endpoints=$EPH member add <name> --peer-urls=http://<ip>:2380
# 2. on the replacement host: Phase 2 with --initial-cluster-state existing and an EMPTY /var/lib/etcd
```

**Before you remove the member**, move etcd's raft leader off it if it leads (B.6 step 1: `endpoint
status -w table`, `move-leader`).

On a host that is **still alive** (only its etcd member is being replaced), step 2 is not enough.
Hold the self-heal first (`echo "held by hand" > /etc/patroni/maintenance.flag`, B.0), otherwise the
30-second timer restarts the Patroni you are about to stop. Then stop `patroni` and `etcd`,
`rm -rf /var/lib/etcd/*`, change `--initial-cluster-state new` to `existing` in
`/etc/systemd/system/etcd.service` (without it etcd refuses to start: `discovery failed … error
validating peerURLs`), `systemctl daemon-reload`, start `etcd`, then start `patroni` and remove the
flag — otherwise etcd crash-loops on the stale data. Then `etcdctl endpoint health --cluster` must show
all members healthy. A same-IP replacement needs no Patroni change; if the IP changed, update
`etcd3.hosts` in every `patroni.yml` (B.1) and `wait_for_etcd.sh`.

## B.8 — Rotate certificates (playbook 16, TLS clusters)

Leaf certificates only; the CA is not rotated here (a CA change needs a trust bundle and is a
separate planned operation).

```bash
# expiry check, anywhere a certificate lives (re-run monthly; the playbook fails under 30 days)
for f in /etc/etcd/tls/server.crt /etc/etcd/tls/peer.crt /etc/etcd/tls/client.crt /etc/patroni/tls/server.pem; do
  [ -f "$f" ] && echo "$f: $(openssl x509 -enddate -noout -in "$f")"
done
```

1. On the admin host: move the current leaf certificates and keys (**not** `ca.*`) into
   `rotated-<epoch>/`, then re-run the Phase 8 `issue` commands — same CA, new leaves.
2. Distribute exactly as in Phase 8 (same paths, owners, modes).
3. **Do not restart etcd.** It re-reads its certificate files on every TLS handshake, and a restart
   would also take Patroni and PostgreSQL down (`Requires=etcd.service`). Prove each member serves
   the new certificate:

   ```bash
   want=$(openssl x509 -noout -serial -in /etc/etcd/tls/server.crt | cut -d= -f2)
   got=$(echo | openssl s_client -connect 192.168.122.150:2379 2>/dev/null | openssl x509 -noout -serial | cut -d= -f2)
   [ "$want" = "$got" ] && echo ok || echo "STALE: still serving $got"      # also port 2380
   ```
4. Per DB node, one at a time, gate (B.0) between nodes: `pctl reload maruf <node> --force`
   (re-reads the REST API and etcd client certificates), then
   `psql -h /var/run/postgresql -qAt -c 'SELECT pg_reload_conf()'` (PostgreSQL re-reads its server
   certificate; no restart).

## B.9 — Major upgrade and rollback (playbooks 17 and 18) — DOWNTIME

This is the most intricate procedure in the repo and it takes the **whole cluster down** for the
length of `pg_upgrade --link`. The method is `pg_upgrade --link` because there is no spare hardware for a
logical-replication cutover, which is also why a backup is mandatory. Read the headers of `playbooks/17_Upgrade_Major.yml` and `18_Rollback_Major.yml` first; the
playbooks contain refusal checks you must replicate by judgement. Rehearse on a clone.

**Preconditions (do not start without all of them):** B.0 gate green; a **full backup newer than
24 hours** and `pgbackrest --stanza=maruf check` passing; the target packages installed; disk for
a second data directory (`--link` shares files, but the new directory still needs its own
catalog and WAL).

**B.9.1 Prepare (no downtime).**

```bash
percona-release setup ppg-17                                   # on every DB node
# Debian: apt-get install -y percona-postgresql-17 percona-postgresql-client-17 <extension packages>
# RHEL:   dnf install -y percona-postgresql17-server percona-postgresql17-contrib <extension packages>
test -x /usr/lib/postgresql/17/bin/pg_upgrade                  # RHEL: /usr/pgsql-17/bin/pg_upgrade
# On the LEADER only: the parent of the new data directory. A hand-built host owns only /postgres/data/16
# (`install -d -o postgres` leaves the parents root-owned), so initdb cannot create /postgres/data/17 itself.
install -d -o postgres -g postgres -m 0755 /postgres/data/17           # Debian layout; not run on RHEL
# On the LEADER only, as postgres: an empty target cluster with the same checksums/encoding, then the dry run
sudo -u postgres /usr/lib/postgresql/17/bin/initdb --data-checksums --encoding=UTF8 -D /postgres/data/17/maruf
cd /tmp && sudo -u postgres /usr/lib/postgresql/17/bin/pg_upgrade --check --link \
  -b /usr/lib/postgresql/16/bin -B /usr/lib/postgresql/17/bin \
  -d /postgres/data/16/maruf -D /postgres/data/17/maruf \
  -o "-c config_file=/postgres/data/16/maruf/postgresql.conf" \
  -O "-c config_file=/postgres/data/17/maruf/postgresql.conf"
```

**B.9.2 Downtime — stop everything, replicas first, the leader last.**

```bash
# every DB node
echo "held by hand" > /etc/patroni/maintenance.flag
cp -a /etc/patroni/patroni.yml /etc/patroni/patroni.yml.pre-upgrade      # the rollback needs this exact file
pctl pause maruf                                                          # once
systemctl stop patroni                                                    # replicas first, leader last
sudo -u postgres /usr/lib/postgresql/16/bin/pg_ctl -D /postgres/data/16/maruf stop -m fast   # a paused Patroni leaves PG running
```

**B.9.3 Upgrade the leader's data directory.**

```bash
cat > /etc/patroni/upgrade_state.yml <<'EOF'
old_version: 16
new_version: 17
old_data_dir: /postgres/data/16/maruf
new_data_dir: /postgres/data/17/maruf
new_server_started: false
upgraded_node: db1
EOF
chown postgres:postgres /etc/patroni/upgrade_state.yml; chmod 0600 /etc/patroni/upgrade_state.yml
ETCDCTL_API=3 etcdctl --endpoints=$EP del /percona_lab/maruf/ --prefix   # the new DCS is built from the upgraded data

# -j = this host's vCPU count
cd /tmp && sudo -u postgres /usr/lib/postgresql/17/bin/pg_upgrade --link -j 4 \
  -b /usr/lib/postgresql/16/bin -B /usr/lib/postgresql/17/bin \
  -d /postgres/data/16/maruf -D /postgres/data/17/maruf \
  -o "-c config_file=/postgres/data/16/maruf/postgresql.conf" \
  -O "-c config_file=/postgres/data/17/maruf/postgresql.conf"
# pg_upgrade does NOT carry the access-control files over:
install -o postgres -g postgres -m 0600 /postgres/data/16/maruf/pg_hba.conf  /postgres/data/17/maruf/pg_hba.conf
install -o postgres -g postgres -m 0600 /postgres/data/16/maruf/pg_ident.conf /postgres/data/17/maruf/pg_ident.conf
```

Edit `patroni.yml` on the leader: `postgresql.data_dir: /postgres/data/17/maruf` and
`postgresql.bin_dir: /usr/lib/postgresql/17/bin` (RHEL: the `…/17/…` equivalents), validate, then
`systemctl start patroni` and wait for `/primary` → `200`. **From this moment the old data
directory is unusable and rollback by B.9.5 is no longer possible** — record it:
`sed -i 's/^new_server_started:.*/new_server_started: true/' /etc/patroni/upgrade_state.yml`.

On the new leader: re-enable archiving (the Phase 4.4 `edit-config` commands, with the **17**
`archive_command` path `/postgres/data/17/maruf/pg_wal/%f`), then rebuild optimiser statistics
(`pg_upgrade` does not carry them): `sudo -u postgres /usr/lib/postgresql/17/bin/vacuumdb --all
--analyze-in-stages -h /var/run/postgresql`.

**B.9.4 Bring the replicas back, then resume.** On each replica, one at a time: update
`patroni.yml` for the new data/bin dirs, make sure `/postgres/data/17/maruf` is empty
(`rm -rf` it if present; `install -d -o postgres -g postgres -m 0700`), `systemctl start patroni`
(it base-backups from the new leader), and wait for a healthy replica. Then `pctl resume maruf` (it prints
`Cluster is not paused` and exits non-zero: the pause flag went with the DCS keys you deleted; harmless),
re-apply the dynamic/sized settings (B.1), gate (B.0), remove the maintenance flag everywhere.
Afterwards, in this order:

1. Set `pg_version` to `17` in `variables.yaml` (if you also use the playbooks).
2. Rolling restart so `archive_mode` takes effect (B.1: replicas, switchover, old leader).
3. Point the tools at the new directory — nothing else does it for you by hand:
   `/etc/pgbackrest.conf` on **db-backup and every DB node** (`pg1-path`, and `pg2-path`/`pg3-path` on
   db-backup: `/postgres/data/16/maruf` → `/postgres/data/17/maruf`; without this `stanza-upgrade`
   fails with `version '17' and path … do not match version '16'`), and `DATA_DIR` in
   `/usr/local/sbin/cluster_health.sh` on every DB node (otherwise the monitor keeps measuring the old
   directory's `pg_wal` and disk, and still reports OK: in the rehearsal `wal_mb` read 369 against the
   old directory and 113 after the edit).
4. **Then** on db-backup: `pgbackrest --stanza=maruf stanza-upgrade`, a new full backup, `check`
   (it fails unless archiving works). Old 16 data directories stay until you remove them.

**B.9.5 Rollback** — **only while `new_server_started` is still `false`** on the upgraded node. After
the new server has started the only way back is B.5 from the pre-upgrade backup.

```bash
# every DB node: hold self-heal (B.0), then stop Patroni
systemctl stop patroni
ETCDCTL_API=3 etcdctl --endpoints=$EP del /percona_lab/maruf/ --prefix                  # once
# on the upgraded node only
mv /postgres/data/16/maruf/global/pg_control.old /postgres/data/16/maruf/global/pg_control
rm -rf /postgres/data/17/maruf
# on EVERY node: back to the pre-upgrade config, and prove it points at the OLD directory
cp -a /etc/patroni/patroni.yml.pre-upgrade /etc/patroni/patroni.yml
grep 'data_dir:' /etc/patroni/patroni.yml          # MUST say /postgres/data/16/maruf — otherwise do NOT start Patroni
rm -f /postgres/data/16/maruf/patroni.dynamic.json # the cached dynamic config still says "paused"
rm -rf /postgres/data/17/maruf
# start the old leader first, wait for /primary, then each replica in turn
systemctl start patroni
pctl resume maruf                                  # prints "Cluster is not paused" if the DCS was rebuilt: harmless
```

Then re-apply the dynamic/sized settings (B.1) and the archiving commands (Phase 4.4, with the
**16** path) — a rebuilt DCS loses both — gate, remove `/etc/patroni/upgrade_state.yml`, release the
flag on every node, and do the B.9.4 "afterwards" steps 2–3 (restart for `archive_mode`, then a
`pgbackrest` stanza check + backup).

---

## Keeping this document honest

This document is a **supported deployment path**, not a tutorial that is allowed to drift. A cluster
built from it must equal one built by `site.yml`.

**For anyone changing the repo (human or AI agent):** a change to a playbook, role, template,
systemd unit, port, path, default or `variables.yaml.example` entry that changes what ends up on a
host **must update this file in the same change**, and a new playbook needs its own section here (or
in Part B). The rules:

1. **Derive, do not invent.** Every command and file comes from the playbook task it mirrors; cite
   the playbook in the phase heading. If you have not derived a step from the playbook, do not
   write it. Say plainly what has not been run (as the status paragraph at the top does).
2. **Re-render the configs, then diff.** The Patroni, HAProxy, PgBouncer, keepalived, unit and SQL
   blocks must equal what the real templates render for the example values. The maintainer keeps a
   drift check that renders the templates and diffs every block in this file; anyone changing a
   template must re-render and compare by hand: extract the task's `content`, render it with the
   example values, and compare ignoring comments and blank lines (`patroni.yml` as parsed YAML).
   Recompute the sizing example when a formula changes (the hand formulas in Phase 3a must keep
   matching the sizing role).
3. **Scripts that live only in a playbook are extracted, not copied** (Phase 7), so they cannot
   drift; keep the placeholder table in step when a placeholder is added.
4. **Playbook numbers** in this file follow the current files in `playbooks/`.

The by-hand day-2 procedures (Part B) are written from the playbook tasks and were then run once
each on the Debian 12 lab as listed in the status paragraph at the top (B.3 only as a rehearsal, B.8
not at all). The playbook equivalents were each run once on a lab clone.

## Further reading

- [Architecture](../ARCHITECTURE.md) — components, data flow, decisions
- [README](../../README.md) — overview, quick start (Ansible path) and status
