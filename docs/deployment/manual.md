# Deployment Method B — Manual (No Ansible)

> **Scope:** The hand-by-hand path, for learning exactly what the playbooks automate. Run these on **all nodes** unless stated otherwise.

**Pick your distro family** — commands differ only in package management and a few paths. The logic (etcd → Patroni → pgpool → pgBackRest → PMM) is identical.

| Area | RHEL / CentOS / Stream 9 | Debian / Ubuntu (12, 22.04, 24.04) |
|------|-------------------------|-----------------------------------|
| Package manager | `dnf` | `apt` (with `apt update`) |
| Percona repo | RPM + `percona-release setup ppg-16` | `.deb` + `percona-release setup ppg-16` |
| PostgreSQL data dir | `/var/lib/pgsql/16/data/pgcluster` | `/postgres/data/16/pgcluster` |
| PostgreSQL bin dir | `/usr/pgsql-16/bin` | `/usr/lib/postgresql/16/bin` |
| PostgreSQL service | `postgresql-16` (systemd) | `postgresql` (via `pg_ctlcluster`) |
| Patroni binary | `/usr/bin/patroni` | `/bin/patroni` |
| **Pgpool config dir** | `/etc/pgpool-II` | `/etc/pgpool2` |
| **Pgpool service name** | `pgpool` | `pgpool2` |
| **Pgpool package** | `percona-pgpool-II-pg16` (4.7) | **PGDG `pgpool2` 4.7.2** + `postgresql-16-pgpool2` |
| Postgres user home | `/var/lib/pgsql` | `/var/lib/postgresql` |

---

## Step 0 — Derive the configuration (pg_autotune, do this first)

The Ansible path measures these values with `playbooks/00_Autotune.yml` and writes them to `.autotune/derived.json`. By hand, you run the same calculator (`tools/pg_autotune.py`, same formulas) on facts you read from each node. Every number in Phases 2–5 comes from one run of it, so use one derived file for the whole cluster.

A VM sold as "4 GB" reports about 3650 MB in `free -m`; the calculator accepts anything from 3584 MB up and refuses less.

Read these on **each DB node** (db1, db2, db3) and on the **backup node**:

```bash
nproc                                                    # cores
free -m | awk '/^Mem:/{print $2}'                        # RAM in MB
cat /sys/fs/cgroup/cpu.max 2>/dev/null || echo "max 100000"   # cgroup CPU limit ('max' = none)
cat /sys/fs/cgroup/memory.max 2>/dev/null || echo max    # cgroup memory limit ('max' = none)
timedatectl show -p NTPSynchronized --value              # must print yes
df -B1 --output=size,avail /var/lib | tail -1            # data volume: total and free bytes
lsblk -no PKNAME "$(findmnt -n -o SOURCE --target /var/lib)" | head -1   # parent disk, e.g. nvme0n1
cat /sys/block/<disk>/queue/rotational                   # 0 = SSD/NVMe, 1 = HDD
```

Round-trip time, from each DB node to each other DB node:

```bash
ping -c 20 -i 0.2 -q <other-node-IP> | tail -1 | awk -F'/' '{print $6}'   # max RTT in ms
```

Two optional measurements make the etcd and clock checks stricter. The Ansible path always takes them; by hand, add them to each node entry when you can:

```bash
# WAL-style fsync latency in ms (etcd needs the heartbeat to exceed twice this). Run on a DB node:
dd if=/dev/zero of=/var/lib/.fsync-test bs=4k count=200 oflag=dsync 2>&1 | tail -1 | awk '{printf "%.2f\n", $(NF-3)/200*1000}'; rm -f /var/lib/.fsync-test
# Clock offset in ms (negative when the clock is behind); the calculator refuses more than 100 ms:
chronyc tracking | awk '/System time/{v=$4*1000; if ($6=="slow") v=-v; printf "%.3f\n", v}'
```

Put the results in `fsync_ms` and `clock_skew_ms`. If etcd runs on separate hosts, list them under `witness_nodes` with only `name`, `rtt_max_ms` and `fsync_ms`; their RTT and fsync count toward the limits, their CPU and RAM do not.

Write the facts to a file on your workstation, one entry per node. The backup node goes in `backup_nodes`. Convert bytes to GB for `wal_gb`, `wal_free_gb` and `data_free_gb`. Set `storage` to `nvme`, `ssd` or `hdd`, and set `rtt_max_ms` on each DB node to the largest value it measured:

```json
{
  "pg_version": 16,
  "nodes": [
    {"name": "db1", "cores": 8, "ram_mb": 32768, "cgroup_cpu_max": "max 100000",
     "cgroup_mem_max": "max", "storage": "nvme", "wal_gb": 200,
     "wal_free_gb": 150, "data_free_gb": 300, "ntp_synced": true, "rtt_max_ms": 0.4},
    {"name": "db2", "...": "same fields, measured on db2"},
    {"name": "db3", "...": "same fields, measured on db3"}
  ],
  "backup_nodes": [
    {"name": "db-backup", "...": "same fields, measured on the backup node"}
  ]
}
```

Run the calculator from the repository root and keep the output:

```bash
python3 tools/pg_autotune.py < facts.json > derived.json
```

If the calculator refuses (for example, mixed hardware or RTT above 100 ms), it prints the cause and exits with status 2. Fix the cause and run it again. It never writes a configuration it cannot defend.

Use `derived.json` in the phases below:

| Derived key | Where it goes |
|-------------|---------------|
| `etcd.heartbeat_interval_ms`, `etcd.election_timeout_ms` | Phase 2, etcd unit (`--heartbeat-interval`, `--election-timeout`) |
| `patroni.ttl`, `patroni.loop_wait`, `patroni.retry_timeout` | Phase 3, `bootstrap.dcs` |
| `postgresql.*` (`max_connections`, `shared_buffers_mb`, `work_mem_mb`, ...) | Phase 3, `bootstrap.dcs.postgresql.parameters` |
| `postgresql_extra.*` (only present for newer majors, e.g. `io_workers` on 18+) | Phase 3, same `parameters` block; omit when the object is empty |
| `per_host.<node>.kernel` | Phase 3, kernel settings (before PostgreSQL starts) |
| `pgpool.num_init_children`, `pgpool.max_pool`, `pgpool.reserved_connections`, `pgpool.listen_backlog_multiplier` | Phase 4, `pgpool.conf` pooling block |
| `pgpool.health_check_period`, `pgpool.sr_check_period` | Phase 4, `pgpool.conf` health checks |
| `per_host.<backup-node>.pgbackrest_process_max` | Phase 5, `pgbackrest.conf` on the backup node |

Keep the derived file. Re-run this step when hardware changes, then apply the changed values to the same files and restart the affected service one node at a time.

## Phase 0 — OS Preparation (all 4 nodes)

```bash
# 1. Hostnames
hostnamectl set-hostname db1      # db2, db3, db-backup respectively

# 2. /etc/hosts — same on every node
cat >> /etc/hosts <<'EOF'
192.168.122.150  db1
192.168.122.151  db2
192.168.122.152  db3
192.168.122.153  db-backup
192.168.122.200  pgpool-vip
EOF

# 3. Firewall: open cluster ports (between nodes)
# RHEL/CentOS:
firewall-cmd --permanent --add-port={2379,2380}/tcp
firewall-cmd --permanent --add-port=5432/tcp
firewall-cmd --permanent --add-port=8008/tcp
firewall-cmd --permanent --add-port=9000/tcp
firewall-cmd --permanent --add-port={9898,9999}/tcp
firewall-cmd --reload

# Debian/Ubuntu (UFW):
ufw allow 2379/tcp
ufw allow 2380/tcp
ufw allow 5432/tcp
ufw allow 8008/tcp
ufw allow 9000/tcp
ufw allow 9898/tcp
ufw allow 9999/tcp
ufw --force enable
```

---

## Phase 1 — Install Percona Packages (all 3 DB nodes + backup node)

#### RHEL / CentOS / Stream 9

```bash
# 1. Enable EPEL and CRB (CodeReady Builder) — needed for libssh2 etc.
dnf install -y epel-release
dnf config-manager --set-enabled crb

# 2. Install Percona release RPM (GPG key comes with the package)
dnf install -y https://repo.percona.com/yum/percona-release-latest.noarch.rpm

# 3. Enable the PostgreSQL 16 Percona repository
percona-release setup ppg-16

# 4. Install everything
dnf install -y \
  percona-postgresql16-server percona-postgresql16-contrib \
  percona-patroni etcd jq \
  percona-pgbackrest
# pgpool-II 4.7 + extensions are installed in Phase 4 (playbook 04)
```

#### Debian / Ubuntu

```bash
# 1. Install prerequisites
apt update && apt install -y curl wget gnupg2

# 2. Download and install Percona release .deb
wget https://repo.percona.com/apt/percona-release_latest.generic_all.deb
apt install -y ./percona-release_latest.generic_all.deb

# 3. Enable the PostgreSQL 16 Percona repository
percona-release setup ppg-16

# 4. Add the PGDG repo + key, then install pgpool2 4.7.2 (pinned)
#    pgpool-II comes from PGDG (apt.postgresql.org), NOT Percona
wget -qO - https://www.postgresql.org/media/keys/ACCC4CF8.asc | gpg --dearmor | tee /usr/share/keyrings/pgdg.gpg > /dev/null
echo "deb [signed-by=/usr/share/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" > /etc/apt/sources.list.d/pgdg.list
apt update
apt install -y pgpool2=4.7.2-1.pgdg* libpgpoolpcp3=4.7.2-1.pgdg* postgresql-16-pgpool2=4.7.2-1.pgdg*

# 5. Install the rest from Percona
apt install -y \
  percona-postgresql-16 \
  percona-patroni etcd \
  percona-pgbackrest
```

> ⚠️ **Debian pgpool2 note:** pgpool-II is installed from **PGDG** (`apt.postgresql.org`) at **4.7.2**, not from the Percona repo (which ships no pgpool-II daemon for Debian). The playbooks add the PGDG repo, remove any old apt pin, and install `pgpool2` + `libpgpoolpcp3` + `postgresql-16-pgpool2` (the extension module) pinned to `4.7.2-1.pgdg*`. Do **not** install the native Debian `pgpool2` 4.3.5 — the playbooks expect 4.7.

---

## Phase 2 — etcd Cluster (db1, db2, db3)

Create `/etc/etcd/etcd.conf` — the token and member IPs **must be identical** on all three nodes; only `name` and `initial-advertise-peer-urls` differ:

```ini
# /etc/etcd/etcd.conf  (db1 example)
ETCD_NAME="db1"
ETCD_DATA_DIR="/var/lib/etcd"
ETCD_LISTEN_CLIENT_URLS="http://0.0.0.0:2379"
ETCD_LISTEN_PEER_URLS="http://0.0.0.0:2380"
ETCD_ADVERTISE_CLIENT_URLS="http://192.168.122.150:2379"
ETCD_INITIAL_ADVERTISE_PEER_URLS="http://192.168.122.150:2380"
ETCD_INITIAL_CLUSTER="db1=http://192.168.122.150:2380,db2=http://192.168.122.151:2380,db3=http://192.168.122.152:2380"
ETCD_INITIAL_CLUSTER_STATE="new"
ETCD_INITIAL_CLUSTER_TOKEN="PostgreSQL_HA_Cluster_1"
```

> Swap `ETCD_NAME` and the two `...ADVERTISE...` values on db2 (`192.168.122.151`) and db3 (`192.168.122.152`).

Create the systemd unit (identical on both distros):

```bash
cat > /etc/systemd/system/etcd.service <<'EOF'
[Unit]
Description=etcd key-value store
Documentation=https://etcd.io/docs/
After=network-online.target
Wants=network-online.target

[Service]
Environment="TOKEN=PostgreSQL_HA_Cluster_1"
# initial-cluster-state is 'new' on a fresh bootstrap, 'existing' on re-runs/reboots
# (the playbook derives this from whether /var/lib/etcd/member already exists)
Environment="CLUSTER_STATE=new"
# per node: db1 shown; on db2 use db2 / 192.168.122.151, on db3 use db3 / 192.168.122.152
Environment="THIS_NAME=db1"
Environment="THIS_IP=192.168.122.150"
Environment="CLUSTER=db1=http://192.168.122.150:2380,db2=http://192.168.122.151:2380,db3=http://192.168.122.152:2380"

ExecStart=/usr/bin/etcd \
  --data-dir=/var/lib/etcd \
  --name ${THIS_NAME} \
  --initial-advertise-peer-urls http://${THIS_IP}:2380 \
  --listen-peer-urls http://${THIS_IP}:2380 \
  --advertise-client-urls http://${THIS_IP}:2379 \
  --listen-client-urls http://${THIS_IP}:2379 \
  --initial-cluster ${CLUSTER} \
  --initial-cluster-state ${CLUSTER_STATE} \
  --initial-cluster-token ${TOKEN} \
  --heartbeat-interval <etcd.heartbeat_interval_ms from Step 0> \
  --election-timeout <etcd.election_timeout_ms from Step 0>

Restart=always
RestartSec=5
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF
```

```bash
# Start etcd on ALL THREE nodes (roughly together — quorum needs 2/3)
systemctl daemon-reload
systemctl enable --now etcd

# Verify quorum from any node
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 endpoint health
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 member list
# All 3 members must show "healthy: true"
```

---

## Phase 3 — Patroni + PostgreSQL (db1, db2, db3)

Create `/etc/patroni/patroni.yml` on **each** node. The structure is the same everywhere; only `name` and the two `connect_address`/etcd host lines change per node.

```yaml
# /etc/patroni/patroni.yml  (db1 example)
namespace: percona_lab
scope: pgcluster
name: db1                       # db2 / db3 on the other nodes

restapi:
  listen: 0.0.0.0:8008
  connect_address: 192.168.122.150:8008   # this node's IP

etcd3:
  hosts: 192.168.122.150:2379,192.168.122.151:2379,192.168.122.152:2379   # ALL etcd endpoints (DCS redundancy)

# Self-fencing: if this Patroni loses DCS quorum / becomes partitioned, it stops
# feeding the kernel watchdog (softdog) and the host is rebooted — preventing a
# stale primary from accepting writes (split-brain protection).
watchdog:
  mode: automatic
  device: /dev/watchdog
  safety_margin: 5

bootstrap:
  dcs:
    # From Step 0 (patroni.ttl / loop_wait / retry_timeout). RTT up to 20 ms: 20 / 5 / 5.
    # RTT 20–100 ms: 30 / 5 / 10. loop_wait + 2 x retry_timeout must stay <= ttl.
    ttl: 20
    loop_wait: 5
    retry_timeout: 5
    maximum_lag_on_failover: 1048576
    # quorum: any one standby may acknowledge a commit, so losing a standby does not stall writes
    # (measured: 26 s stall with synchronous_mode: true, 2.5 s with quorum). Needs Patroni 4.0+.
    synchronous_mode: quorum
    synchronous_node_count: 1

    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
        wal_level: replica
        hot_standby: "on"
        max_wal_senders: 10
        max_replication_slots: 20
        wal_log_hints: "on"
        wal_keep_size: "1GB"
        synchronous_commit: "on"      # with synchronous_mode quorum or true; omit when synchronous_mode is false
        # a pgpool node that loses power leaves half-open connections on the servers; without
        # keepalives they stay for 2 hours and eat max_connections after a failover
        tcp_keepalives_idle: 30
        tcp_keepalives_interval: 5
        tcp_keepalives_count: 3
        # TLS (only when pg_hba uses hostssl): ssl: "on", ssl_cert_file, ssl_key_file and ssl_ca_file must point at the
        # per-node certificate (playbook 09 writes them to /etc/patroni/tls). Without the three files PostgreSQL
        # cannot start; with hostssl rules and pgpool `ssl = off` pgpool is refused by its own backends.
        logging_collector: "on"
        # Autotuned values from Step 0 (postgresql.* in derived.json). Add them here:
        #   shared_buffers, effective_cache_size, work_mem, maintenance_work_mem,
        #   max_connections, wal_buffers, min_wal_size / max_wal_size (from *_gb),
        #   max_slot_wal_keep_size (from max_slot_wal_keep_size_gb), random_page_cost,
        #   effective_io_concurrency, max_worker_processes, max_parallel_workers,
        #   max_parallel_workers_per_gather, max_parallel_maintenance_workers,
        #   autovacuum_max_workers, jit (off by default), and huge_pages: try (switch to on after the lab check)
        #   Also set: password_encryption: scram-sha-256 (explicit; new passwords become SCRAM verifiers)
        archive_mode: "off"
        archive_timeout: 600s
        # NOTE: no archive_command here — archiving is OFF by default. If you run
        # pgBackRest (play 05), it re-enables archive_mode and sets the pgbackrest
        # archive-push/archive-get commands.

  initdb:
    - encoding: UTF8
    - data-checksums

  pg_hba:
    # Mirrors playbook 03: no trust, no 0.0.0.0/0. Replace 192.168.122.0/24
    # with your DB-node subnet; use hostssl instead of host when TLS is on.
    - local all all peer
    - host replication replicator 127.0.0.1/32 scram-sha-256
    - host replication replicator ::1/128 scram-sha-256
    - host replication replicator 192.168.122.0/24 scram-sha-256
    - host all all 192.168.122.0/24 scram-sha-256

  users:
    admin:
      password: CHANGE_ME_ADMIN
      options:
        - createrole
        - createdb
    percona:
      password: CHANGE_ME_PERCONA
      options:
        - createrole
        - createdb
    pgpool:
      password: CHANGE_ME_PGPOOL
      options:
        - createrole
        - createdb

postgresql:
  cluster_name: cluster_1
  listen: 0.0.0.0:5432
  connect_address: 192.168.122.150:5432   # this node's IP
  data_dir: /postgres/data/16/pgcluster         # DEBIAN PATH — change for RHEL below
  bin_dir: /usr/lib/postgresql/16/bin      # DEBIAN PATH — change for RHEL below
  pgpass: /tmp/pgpass0
  authentication:
    replication:
      username: replicator
      password: CHANGE_ME_REPLICATOR
    superuser:
      username: postgres
      password: CHANGE_ME_POSTGRES
  parameters:
    unix_socket_directories: /var/run/postgresql
  create_replica_methods:
    - basebackup
  basebackup:
    checkpoint: 'fast'

  # Active switchover signal: on promotion, immediately tell pgpool
  # (pcp_promote_node on every pgpool node) instead of waiting for sr_check
  # polling to notice the role change. Patroni reads callbacks from the
  # postgresql: subsection.
  callbacks:
    on_role_change: /usr/local/sbin/pgpool_role_signal.sh

tags:
  nofailover: false
  noloadbalance: false
  clonefrom: false
  nosync: false
```

> 📋 **Path differences for `patroni.yml`:**
> - **RHEL/CentOS:** `data_dir: /var/lib/pgsql/16/data/pgcluster`, `bin_dir: /usr/pgsql-16/bin`
> - **Debian/Ubuntu:** `data_dir: /postgres/data/16/pgcluster`, `bin_dir: /usr/lib/postgresql/16/bin`

#### Kernel settings (apply before PostgreSQL starts)

Hugepages must be allocated before PostgreSQL starts. Write the `per_host.<node>.kernel` values from Step 0 to `/etc/sysctl.d/90-postgres.conf` on each DB node, then load them:

```bash
cat > /etc/sysctl.d/90-postgres.conf <<'SYSCTL'
vm.nr_hugepages = <kernel["vm.nr_hugepages"] from Step 0>
vm.dirty_background_bytes = <kernel["vm.dirty_background_bytes"] from Step 0>
vm.dirty_bytes = <kernel["vm.dirty_bytes"] from Step 0>
vm.swappiness = 1
net.core.somaxconn = 4096
SYSCTL
sysctl -p /etc/sysctl.d/90-postgres.conf
grep HugePages_Total /proc/meminfo     # must equal vm.nr_hugepages; if not, reboot or drain the node
```

#### Initialize PostgreSQL + systemd unit

##### RHEL / CentOS / Stream 9

```bash
# Data directory will be created by Patroni on bootstrap
mkdir -p /var/lib/pgsql/16 /etc/patroni
chown -R postgres:postgres /var/lib/pgsql

# systemd unit (Patroni binary at /usr/bin/patroni)
cat > /etc/systemd/system/patroni.service <<'EOF'
[Unit]
Description=Runners to orchestrate a high-availability PostgreSQL
After=syslog.target network-online.target etcd.service
Wants=network-online.target
Requires=etcd.service   # etcd is co-located on this node

[Service]
Type=simple
User=postgres
Group=postgres
ExecStartPre=/usr/local/sbin/wait_for_etcd.sh
ExecStart=/usr/bin/patroni /etc/patroni/patroni.yml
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
```

##### Debian / Ubuntu

```bash
# Create the cluster with pg_createcluster (on PRIMARY ONLY - db1)
mkdir -p /postgres/data/16 /etc/patroni
chown -R postgres:postgres /postgres

# On PRIMARY (db1) only:
pg_createcluster 16 pgcluster -d /postgres/data/16/pgcluster

# Stop it so Patroni can take over
pg_ctlcluster 16 pgcluster stop

# systemd unit (Patroni binary at /bin/patroni)
cat > /etc/systemd/system/patroni.service <<'EOF'
[Unit]
Description=Runners to orchestrate a high-availability PostgreSQL
After=syslog.target network-online.target etcd.service
Wants=network-online.target
Requires=etcd.service   # etcd is co-located on this node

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
```

#### Bootstrap the cluster — start the primary FIRST

```bash
# On db1 ONLY — this creates the data directory and makes db1 the leader
systemctl enable --now patroni

# Wait ~30 seconds for initdb + leader lock
patronictl -c /etc/patroni/patroni.yml list
# db1 should appear as Leader

# Now start replicas — db2, db3
systemctl enable --now patroni

# Wait ~1-2 minutes for pg_basebackup + catch-up
patronictl -c /etc/patroni/patroni.yml list
# db1 Leader, db2 Streaming, db3 Streaming, lag 0
```

> 🧠 **Why primary first?** If you start a replica before any primary exists, Patroni would *also* try to bootstrap — two nodes racing to initdb is chaos. The leader lock in etcd prevents a real split-brain, but starting in order is clean and predictable.

---

## Phase 4 — pgpool-II + Watchdog + VIP (db1, db2, db3)

The full `pgpool.conf` is long — here is the **watchdog-relevant essence** (per node; the `pgpool_node_id` file differs: `0`, `1`, `2`).

> 📋 **Config directory and package version differences:**
> - **RHEL/CentOS:** `/etc/pgpool-II`, pgpool-II 4.7 (Percona package), watchdog **inline in `pgpool.conf`**
> - **Debian/Ubuntu:** `/etc/pgpool2`, pgpool-II 4.7 (PGDG repo), watchdog **inline in `pgpool.conf`**

#### RHEL/CentOS (pgpool-II 4.7) — Watchdog in pgpool.conf

```ini
# pgpool.conf  (db1 example — key lines)
listen_addresses = '*'
port = 9999
socket_dir = '/var/run/postgresql'

backend_hostname0 = '192.168.122.150'
backend_port0 = 5432
backend_weight0 = 1
backend_data_directory0 = '/var/lib/pgsql/16/data/pgcluster'   # RHEL PATH
backend_flag0 = 'ALLOW_TO_FAILOVER'
backend_application_name0 = 'db1'                  # Patroni member name; auto_failback matches standbys by it

backend_hostname1 = '192.168.122.151'
backend_port1 = 5432
backend_weight1 = 1
backend_data_directory1 = '/var/lib/pgsql/16/data/pgcluster'   # RHEL PATH
backend_flag1 = 'ALLOW_TO_FAILOVER'
backend_application_name1 = 'db2'                  # Patroni member name; auto_failback matches standbys by it

backend_hostname2 = '192.168.122.152'
backend_port2 = 5432
backend_weight2 = 1
backend_data_directory2 = '/var/lib/pgsql/16/data/pgcluster'   # RHEL PATH
backend_flag2 = 'ALLOW_TO_FAILOVER'
backend_application_name2 = 'db3'                  # Patroni member name; auto_failback matches standbys by it

# Pooling (from Step 0, pgpool block in derived.json)
num_init_children = <pgpool.num_init_children>
max_pool = <pgpool.max_pool>
reserved_connections = <pgpool.reserved_connections>
listen_backlog_multiplier = <pgpool.listen_backlog_multiplier>
child_life_time = 3600
child_max_connections = 1000
connection_life_time = 120      # NOT 0: idle pooled server connections must expire, or after a VIP move
                                # the old holder's idle connections eat max_connections on the primary
client_idle_limit = 300
reset_query_list = 'ABORT; DISCARD ALL'

# Health checks
health_check_period = <pgpool.health_check_period>
health_check_timeout = 10
health_check_user = 'pgpool'
health_check_password = 'CHANGE_ME_HEALTH'

# Streaming replication check
sr_check_period = <pgpool.sr_check_period>
sr_check_user = 'pgpool'
sr_check_password = 'CHANGE_ME_HEALTH'
delay_threshold = 10000000

# PCP
pcp_listen_addresses = '*'
pcp_port = 9898
pcp_socket_dir = '/var/run/postgresql'
```

And the watchdog section, inside the same `pgpool.conf` (4.7 parameter names):

```ini
# watchdog section of pgpool.conf (db1 example)
use_watchdog = on
wd_lifecheck_method = heartbeat
wd_monitoring_interfaces_list = 'eth0'

# Watchdog nodes — indexed tuples, ALL 3 on EVERY node (Pgpool 4.7 format)
hostname0 = '192.168.122.150'
wd_port0 = 9000
pgpool_port0 = 9999
hostname1 = '192.168.122.151'
wd_port1 = 9000
pgpool_port1 = 9999
hostname2 = '192.168.122.152'
wd_port2 = 9000
pgpool_port2 = 9999

# Local node priority + auth key (unindexed in 4.7)
# wd_priority is computed per node as wd_priority_base + (3 - node_index):
# db1=3, db2=2, db3=1 (this is the db1 example)
wd_priority = 3
wd_authkey = 'CHANGE_ME_WD_AUTH'

# Exit pgpool if the watchdog loses quorum (prevents split-brain VIP)
# (wd_quorum_exit removed - not a pgpool-II 4.7 parameter; the watchdog
# leader resigns the delegate_ip when it loses quorum)

# Heartbeat (4.7 names: heartbeat_hostname, heartbeat_port, heartbeat_device)
heartbeat_hostname0 = '192.168.122.151'
heartbeat_port0 = 9694
heartbeat_device0 = 'eth0'
heartbeat_hostname1 = '192.168.122.152'
heartbeat_port1 = 9694
heartbeat_device1 = 'eth0'

# Virtual IP — only active on the watchdog leader
delegate_ip = '192.168.122.200'
if_cmd_path = '/usr/sbin'
if_up_cmd = '/usr/bin/sudo /usr/sbin/ip addr add 192.168.122.200/24 dev eth0 label eth0:pgpool'
if_down_cmd = '/usr/bin/sudo /usr/sbin/ip addr del 192.168.122.200/24 dev eth0'
arping_path = '/usr/sbin'
arping_cmd = '/usr/bin/sudo /usr/sbin/arping -U 192.168.122.200 -w 1 -I eth0'
```

#### Remaining `pgpool.conf` settings (RHEL and Debian, same values)

The blocks above hold the lines that differ per node or per distro. Add these too; they are the rest of what playbook 04 writes:

```ini
enable_pool_hba = on
pool_passwd = 'pool_passwd'
authentication_timeout = 60
ssl = off                                  # TLS: set 'on' with the three lines below, and ONLY together with hostssl rules on the servers
#ssl_cert = '/etc/patroni/tls/server.crt'  # per-node certificate from playbook 09 (any readable path works)
#ssl_key = '/etc/patroni/tls/server.key'
#ssl_ca_cert = '/etc/patroni/tls/ca.crt'
load_balance_mode = on
ignore_leading_white_space = on
white_function_list = ''
black_function_list = 'nextval,setval,lastval,currval'
database_redirect_preference_list = ''
app_name_redirect_preference_list = ''
allow_sql_comments = off
backend_clustering_mode = 'streaming_replication'
health_check_database = 'postgres'
health_check_max_retries = 3
health_check_retry_delay = 1
connect_timeout = 1000                     # MILLISECONDS (default 10000); 10 marks a slightly slow healthy node down
sr_check_database = 'postgres'
memory_cache_enabled = off
log_destination = 'stderr'
log_line_prefix = '%t [%p]: [%l-1] user=%u,db=%d,app=%a,client=%h '
log_connections = on
log_hostname = off
log_statement = 'ddl'
log_per_node_statement = on
log_standby_delay = 'always'
log_min_messages = 'info'
pid_file_name = '/var/run/pgpool/pgpool.pid'     # Debian: pgpool2.pid
logdir = '/var/log/pgpool'                       # Debian: /var/log/pgpool2
```

#### Debian/Ubuntu (pgpool-II 4.7) — Inline Watchdog Config

```ini
# pgpool.conf  (db1 example — key lines, watchdog INLINE)
listen_addresses = '*'
port = 9999
socket_dir = '/var/run/postgresql'

backend_hostname0 = '192.168.122.150'
backend_port0 = 5432
backend_weight0 = 1
backend_data_directory0 = '/postgres/data/16/pgcluster'   # DEBIAN PATH
backend_flag0 = 'ALLOW_TO_FAILOVER'
backend_application_name0 = 'db1'                  # Patroni member name; auto_failback matches standbys by it

backend_hostname1 = '192.168.122.151'
backend_port1 = 5432
backend_weight1 = 1
backend_data_directory1 = '/postgres/data/16/pgcluster'   # DEBIAN PATH
backend_flag1 = 'ALLOW_TO_FAILOVER'
backend_application_name1 = 'db2'                  # Patroni member name; auto_failback matches standbys by it

backend_hostname2 = '192.168.122.152'
backend_port2 = 5432
backend_weight2 = 1
backend_data_directory2 = '/postgres/data/16/pgcluster'   # DEBIAN PATH
backend_flag2 = 'ALLOW_TO_FAILOVER'
backend_application_name2 = 'db3'                  # Patroni member name; auto_failback matches standbys by it

# Pooling (from Step 0, pgpool block in derived.json)
num_init_children = <pgpool.num_init_children>
max_pool = <pgpool.max_pool>
reserved_connections = <pgpool.reserved_connections>
listen_backlog_multiplier = <pgpool.listen_backlog_multiplier>

# Health checks
health_check_period = <pgpool.health_check_period>
health_check_timeout = 10
health_check_user = 'pgpool'
health_check_password = 'CHANGE_ME_HEALTH'

# Streaming replication check
sr_check_period = <pgpool.sr_check_period>
sr_check_user = 'pgpool'
sr_check_password = 'CHANGE_ME_HEALTH'
delay_threshold = 10000000

# PCP
pcp_listen_addresses = '*'
pcp_port = 9898
pcp_socket_dir = '/var/run/postgresql'

# Watchdog (INLINE in pgpool.conf — 4.7 parameter names)
use_watchdog = on
wd_lifecheck_method = 'heartbeat'

# Watchdog nodes (indexed: 0,1,2 — must list ALL nodes)
hostname0 = '192.168.122.150'
wd_port0 = 9000
pgpool_port0 = 9999
hostname1 = '192.168.122.151'
wd_port1 = 9000
pgpool_port1 = 9999
hostname2 = '192.168.122.152'
wd_port2 = 9000
pgpool_port2 = 9999

# Local node priority + auth key (unindexed in 4.7)
# wd_priority is computed per node as wd_priority_base + (3 - node_index):
# db1=3, db2=2, db3=1 (this is the db1 example)
wd_priority = 3
wd_authkey = 'CHANGE_ME_WD_AUTH'

# Heartbeat (4.7 names: heartbeat_hostname, heartbeat_port, heartbeat_device)
heartbeat_hostname0 = '192.168.122.151'
heartbeat_port0 = 9694
heartbeat_device0 = 'enp3s0'
heartbeat_hostname1 = '192.168.122.152'
heartbeat_port1 = 9694
heartbeat_device1 = 'enp3s0'

# Virtual IP — only active on the watchdog leader
delegate_IP = '192.168.122.200'
if_cmd_path = '/usr/sbin'
if_up_cmd = '/usr/bin/sudo /usr/sbin/ip addr add 192.168.122.200/24 dev enp3s0 label enp3s0:pgpool'
if_down_cmd = '/usr/bin/sudo /usr/sbin/ip addr del 192.168.122.200/24 dev enp3s0'
arping_path = '/usr/sbin'
arping_cmd = '/usr/bin/sudo /usr/sbin/arping -U 192.168.122.200 -w 1 -I enp3s0'
```

> 🔑 **Debian vs RHEL parameter differences (both 4.7):**
> | 4.7 (CentOS) | 4.7 (Debian) |
> |-----------------------------|------------------------|
> | `delegate_ip` | `delegate_IP` (uppercase) |
> | watchdog inline in `pgpool.conf` | watchdog inline in `pgpool.conf` |
> | (all other watchdog params identical) | |

Per-node files (identical on both distros except config dir):

```bash
# db1 → 0, db2 → 1, db3 → 2
echo -n "0" > /etc/pgpool-II/pgpool_node_id    # RHEL path
# echo -n "0" > /etc/pgpool2/pgpool_node_id    # Debian path

# pgpool runs as postgres, so it raises the VIP through sudo. The VIP commands in
# pgpool.conf must start with the ABSOLUTE path /usr/bin/sudo: pgpool 4.7 prefixes a
# bare first word with if_cmd_path and refuses to start when /usr/sbin/sudo is missing.
# Do not put CapabilityBoundingSet= in the pgpool systemd drop-in: sudo needs
# CAP_SETUID/SETGID/AUDIT_WRITE, and without them every VIP command fails and the VIP
# never comes up. AmbientCapabilities=CAP_NET_ADMIN CAP_NET_RAW is enough.
cat > /etc/sudoers.d/pgpool-vip <<'EOF'
postgres ALL=(ALL) NOPASSWD: /usr/sbin/ip, /usr/sbin/arping
EOF
chmod 440 /etc/sudoers.d/pgpool-vip
```

> 📋 **Config dir for these files:**
> - **RHEL/CentOS:** `/etc/pgpool-II/`
> - **Debian/Ubuntu:** `/etc/pgpool2/`

Create the PCP passfile and pool password file:

```bash
# PCP user (pgpool_pcp / your password) — MD5 hash.
# pgpool-II 4.7 accepts ONLY an MD5 hash in pcp.conf (documented format, made with
# pg_md5). It is the one MD5 use left in the stack and only guards the pcp_* channel:
# use a long random password that is not reused anywhere, and firewall port 9898
# to the DB nodes (PCP has no access list; the role-signal script needs it
# reachable between nodes). The playbook computes the hash with Ansible's
# hash('md5') filter so passwords containing '$' are hashed correctly.
# There is no PostgreSQL role for the PCP user any more.
pg_md5 -p -u pgpool_pcp   # manual alternative → /etc/pgpool-II/pcp.conf

# Passfile for the pcp_* commands that run as postgres (the role-signal callback and the
# reattach timer use it; without it they cannot authenticate). Same password as above.
echo '*:9898:pgpool_pcp:CHANGE_ME_PCP' > /etc/pgpool-II/.pcppass
chown postgres:postgres /etc/pgpool-II/.pcppass && chmod 0600 /etc/pgpool-II/.pcppass

# PostgreSQL user passwords for pgpool (plaintext file works with SCRAM)
# The playbook writes pgpool_admin, health_check_user (pgpool), and postgres entries
echo "pgpool_admin:CHANGE_ME_PGPOOL_ADMIN" > /etc/pgpool-II/pool_passwd
echo "pgpool:CHANGE_ME_PGPOOL"            >> /etc/pgpool-II/pool_passwd
echo "postgres:CHANGE_ME_POSTGRES"        >> /etc/pgpool-II/pool_passwd
# one line per application role that connects through pgpool (same password as in PostgreSQL):
# echo "app:APP_PASSWORD" >> /etc/pgpool-II/pool_passwd
chown postgres:postgres /etc/pgpool-II/pool_passwd /etc/pgpool-II/pcp.conf
chmod 0640 /etc/pgpool-II/pool_passwd /etc/pgpool-II/pcp.conf

# Client authentication through pgpool: SCRAM only, no trust, no 0.0.0.0/0.
# Replace the subnet with your DB-node subnet and add application networks.
cat > /etc/pgpool-II/pool_hba.conf <<'EOF'
# TYPE  DATABASE  USER  ADDRESS            METHOD
local   all       all                      scram-sha-256
host    all       all   127.0.0.1/32       scram-sha-256
host    all       all   ::1/128            scram-sha-256
host    all       all   192.168.122.0/24   scram-sha-256
EOF
chown postgres:postgres /etc/pgpool-II/pool_hba.conf
```

Optional (the playbook's `pgpool_encrypt_passwords: true`): keep the pgpool passwords AES-encrypted. Create one key, copy the **same** file to every pgpool node as `~postgres/.pgpoolkey` (mode 0600), then write the encrypted strings with `pg_enc -k ~postgres/.pgpoolkey '<password>'`. Prefix the output with `AES` in `pool_passwd` (`user:AES<output>`) and in the `health_check_password` / `sr_check_password` lines of `pgpool.conf`. This path has not been run on a cluster yet; check that pgpool starts and authenticates on every node.

> 📋 **Config dir for these files:**
> - **RHEL/CentOS:** `/etc/pgpool-II/`
> - **Debian/Ubuntu:** `/etc/pgpool2/`

pgpool is only the **connection pooler**. Patroni alone promotes, demotes and re-clones; pgpool runs no command on failover and has no online-recovery settings. In `pgpool.conf` keep these three empty and set the rest as shown (the playbook derives the timeout from Patroni's timing):

```ini
failover_command = ''
failback_command = ''
follow_primary_command = ''
auto_failback = on                  # pgpool re-attaches a standby itself, once it streams
auto_failback_interval = 15
detach_false_primary = off          # a switchover can briefly confuse it; do not let it detach either primary
failover_on_backend_error = off
search_primary_node_timeout = 10    # keep it short: pgpool cannot re-attach anything while it searches (measured: 60 gave a 60 s outage after an in-place restart)
```

No `failover.sh` or `follow_master.sh` is deployed.

Only two things connect pgpool to Patroni, and both only read Patroni and tell the local pgpool which node leads: the `on_role_change` callback (`files/pgpool_role_signal.sh`, Phase 3) and the routing-role timer below (`reattach_nodes.sh` in playbook 04, every 5 s as `postgres`) that re-attaches the Patroni Leader when pgpool has it marked down (Patroni restarted PostgreSQL in place, and `auto_failback` only re-attaches standbys) and repeats the role correction if the callback was missed. Neither changes PostgreSQL.

> 📄 The repository's `playbooks/04_Configure_Pgpool.yml` contains the **complete, working** versions of every file above, inline. For a manual deployment, copy them from there — they are battle-tested.

### PostgreSQL roles for pgpool and the routing-role timer

pgpool needs two roles in PostgreSQL. Create them **once, on the current Patroni Leader** (they replicate), using the passwords from `pool_passwd` / `pgpool.conf`. Keep the passwords out of shell history and out of files (the SQL goes to psql on stdin):

```bash
sudo -u postgres /usr/pgsql-16/bin/psql -h /var/run/postgresql -v ON_ERROR_STOP=1 -X -d postgres <<'SQL'
CREATE ROLE pgpool_admin WITH LOGIN SUPERUSER PASSWORD 'CHANGE_ME_PGPOOL_ADMIN';
CREATE ROLE pgpool WITH LOGIN PASSWORD 'CHANGE_ME_HEALTH';
GRANT pg_monitor TO pgpool;     -- without it pgpool cannot read the standby lag
SQL
# Debian: /usr/bin/psql
```

Each application role that logs in through the VIP also needs a line in `pool_passwd` (see Phase 4, password file), or pgpool answers `pool_passwd file does not contain an entry`.

### The routing-role timer (required)

Patroni, not pgpool, handles a failover. After Patroni restarts the primary in place (a crash or `patronictl restart`), pgpool marks that primary down and `auto_failback` only re-attaches standbys; without this timer the write endpoint stays broken (measured: 64 s, then writes to a replica). The timer runs every 5 s as `postgres`, re-attaches the Patroni Leader when pgpool has it marked down, and repeats the role correction if the callback was missed. It only talks to the local pgpool and never changes PostgreSQL. It needs `jq`.

```bash
# RHEL paths shown. Debian: /etc/pgpool2 and /var/log/pgpool2
install -d -o postgres -g postgres -m 0755 /var/log/pgpool      # pgpool's logdir; the script writes reattach.log here
cat > /etc/pgpool-II/reattach_nodes.sh <<'SCRIPT'
#!/bin/bash
# Keep pgpool's view of the primary equal to Patroni's: re-attach the
# Patroni Leader if pgpool detached it, and correct a routing-role
# mismatch (pgpool's routing role diverges from the actual primary, pg_role).
# Runs as postgres (systemd timer), uses .pcppass for PCP auth.
# Reads Patroni; writes only to the local pgpool (PCP). Never touches
# PostgreSQL.
#
# SAFETY - hardened against thrash:
#   - Acts ONLY when Patroni (the authoritative leader source,
#     guaranteed single by etcd lease) confirms this node is
#     the Leader. A transient sr_check read showing two nodes
#     as pg_role=primary during a promotion cannot trigger
#     a promote on the old primary, because Patroni will not
#     name it Leader.
#   - Requires the same mismatch to be stable across 2
#     consecutive timer runs (state file), so a momentary
#     read during a race window is never acted upon.
#   - Performs at most ONE correction per run.

PCP_PORT=9898
PCP_USER=pgpool_pcp
export PCPPASSFILE=/etc/pgpool-II/.pcppass
LOG_FILE="/var/log/pgpool/reattach.log"
STATE_FILE="/var/log/pgpool/reattach_state"

# Authoritative Patroni leader - the single source of truth.
# patronictl -f json emits one compact JSON array on a single line,
# so select the Leader directly with jq rather than line-splitting.
PATRONI_LEADER_IP=""
PATRONI_LEADER_MEMBER=""
PATRONI_LEADER_JSON=$(patronictl -c /etc/patroni/patroni.yml list -f json 2>/dev/null | jq -c '.[] | select(.Role == "Leader")' | head -1)
if [ -n "$PATRONI_LEADER_JSON" ]; then
    PATRONI_LEADER_IP=$(echo "$PATRONI_LEADER_JSON" | jq -r '.Host')
    PATRONI_LEADER_MEMBER=$(echo "$PATRONI_LEADER_JSON" | jq -r '.Member')
fi
if [ -n "$PATRONI_LEADER_MEMBER" ]; then
    echo "$(date): Patroni Leader confirmed: $PATRONI_LEADER_MEMBER ($PATRONI_LEADER_IP)"
else
    echo "$(date): WARN - could not determine Patroni Leader, skipping role corrections this run"
fi

# Number of backends to check (exactly matches the pg_nodes group)
NUM_BACKENDS=3
NEW_MISMATCH=0
for idx in $(seq 0 $(( NUM_BACKENDS - 1 ))); do
    LINE=$(pcp_node_info -h localhost -p $PCP_PORT -U $PCP_USER -w $idx 2>/dev/null)
    [ -z "$LINE" ] && continue
    # fields: host port status_code weight status pg_status role pg_role ...
    STATUS=$(echo "$LINE" | awk '{print $5}')
    PG_STATUS=$(echo "$LINE" | awk '{print $6}')
    ROLE=$(echo "$LINE" | awk '{print $7}')
    PG_ROLE=$(echo "$LINE" | awk '{print $8}')
    HOST=$(echo "$LINE" | awk '{print $1}')

    # The Patroni Leader is up, but pgpool still has it marked down. This
    # happens when Patroni restarts PostgreSQL in place (crash, restart,
    # parameter change): pgpool detaches the primary on the failed health
    # check and auto_failback only re-attaches standbys. Only the confirmed
    # Leader is attached here; returning standbys are auto_failback's job.
    if [ "$STATUS" = "down" ] && [ "$PG_STATUS" = "up" ] && [ "$HOST" = "$PATRONI_LEADER_IP" ]; then
        echo "$(date): Attaching node $idx ($HOST) - confirmed Patroni Leader, backend up, pgpool marks it down"
        pcp_attach_node -h localhost -p $PCP_PORT -U $PCP_USER -w $idx >> "$LOG_FILE" 2>&1
        echo "$(date): Attach performed - exiting (one correction per run)"
        : > "$STATE_FILE"
        exit 0
    fi

    # Routing role is stale. Requires ALL of:
    #   1. backend up and pgpool marks it up
    #   2. sr_check says pg_role=primary
    #   3. routing role != primary (the mismatch)
    #   4. Patroni authoritatively confirms THIS node is Leader
    #      (blocks the old primary during split-brain window)
    #   5. same mismatch seen on the previous run (stability)
    if [ "$STATUS" = "up" ] && [ "$PG_STATUS" = "up" ] && \
       [ "$PG_ROLE" = "primary" ] && [ "$ROLE" != "primary" ] && \
       [ "$HOST" = "$PATRONI_LEADER_IP" ]; then
        if grep -q "^MISMATCH:$idx$" "$STATE_FILE" 2>/dev/null; then
            echo "$(date): Correcting routing role - node $idx ($HOST) confirmed Patroni Leader ($PATRONI_LEADER_MEMBER), mismatch stable across 2 runs"
            pcp_promote_node -h localhost -p $PCP_PORT -U $PCP_USER -w $idx >> "$LOG_FILE" 2>&1
            echo "$(date): Role correction performed - exiting (one correction per run)"
            : > "$STATE_FILE"
            exit 0
        else
            echo "$(date): Node $idx ($HOST) pg_role=primary but routing role=$ROLE - mismatch observed, awaiting confirmation run"
            echo "MISMATCH:$idx" > "$STATE_FILE"
            NEW_MISMATCH=1
        fi
    fi
done

# No stable mismatch recorded this run - reset state
if [ "$NEW_MISMATCH" -eq 0 ]; then
    : > "$STATE_FILE"
fi
exit 0
SCRIPT
chown postgres:postgres /etc/pgpool-II/reattach_nodes.sh && chmod 755 /etc/pgpool-II/reattach_nodes.sh

cat > /etc/systemd/system/pgpool-reattach.service <<'UNIT'
[Unit]
Description=Sync pgpool routing role with the Patroni leader
After=network.target

[Service]
Type=oneshot
User=postgres
Group=postgres
ExecStart=/etc/pgpool-II/reattach_nodes.sh
UNIT

cat > /etc/systemd/system/pgpool-reattach.timer <<'UNIT'
[Unit]
Description=Periodically sync pgpool routing role with the Patroni leader

[Timer]
OnBootSec=60
OnUnitActiveSec=5
Unit=pgpool-reattach.service

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload && systemctl enable --now pgpool-reattach.timer
```

Run pgpool as `postgres` (the playbook does this on both distros) with a systemd drop-in, then start it on **all three nodes**:

```bash
# RHEL: /etc/systemd/system/pgpool.service.d/override.conf   (Debian: pgpool2.service.d)
mkdir -p /etc/systemd/system/pgpool.service.d
cat > /etc/systemd/system/pgpool.service.d/override.conf <<'UNIT'
[Unit]
After=network-online.target
Wants=network-online.target
[Service]
Restart=always
RestartSec=5
User=postgres
Group=postgres
RuntimeDirectory=pgpool
AmbientCapabilities=CAP_NET_ADMIN CAP_NET_RAW
TimeoutStopSec=3
SendSIGKILL=yes
UNIT
systemctl daemon-reload
```


```bash
# RHEL/CentOS:
systemctl enable --now pgpool

# Debian/Ubuntu:
systemctl enable --now pgpool2

# Verify watchdog + VIP from any node
pcp_watchdog_info -h localhost -p 9898 -U pgpool_pcp -w
# One node is "LEADER" and owns 192.168.122.200
ip addr show eth0 | grep 192.168.122.200    # RHEL (or your NIC)
# ip addr show enp3s0 | grep 192.168.122.200  # Debian (predictable NIC name)
```

---

## Phase 5 — pgBackRest (backup node `.153` + PG nodes)

> 📋 **Postgres user home:**
> - **RHEL/CentOS:** `/var/lib/pgsql`
> - **Debian/Ubuntu:** `/var/lib/postgresql`

```bash
# On the backup node (.153)
mkdir -p /postgres/pgbackup
chown -R postgres:postgres /postgres

# SSH key exchange: backup node ↔ each PG node (as postgres user)
# 1. On backup node:  sudo -iu postgres ssh-keygen -t rsa -b 4096
# 2. Copy key to each PG node:  sudo -iu postgres ssh-copy-id postgres@db1 (etc.)
# 3. Also allow postgres@dbX to SSH into the backup node (for archiving)

# /etc/pgbackrest.conf on the BACKUP node
cat > /etc/pgbackrest.conf <<'EOF'
[global]
repo1-path = /postgres/pgbackup
repo1-retention-archive-type = full
process-max = <per_host.db-backup.pgbackrest_process_max from Step 0>
repo1-retention-full = 2
repo1-retention-diff = 7

[pgcluster]
pg1-host = db1                          # hostname (the playbook uses node fqdn)
pg1-host-user = postgres
pg1-path = /postgres/data/16/pgcluster      # DEBIAN PATH — change for RHEL
pg1-port = 5432
EOF

# /etc/pgbackrest.conf on each PG NODE (client only, for archiving)
cat > /etc/pgbackrest.conf <<'EOF'
[global]
repo1-host = db-backup                  # hostname of the backup node
repo1-host-user = postgres
protocol-timeout = 30                   # fail fast on a hung SSH session

[pgcluster]
pg1-path = /postgres/data/16/pgcluster      # DEBIAN PATH — change for RHEL
EOF
```

> 📋 **pgBackRest `pg1-path` values:**
> - **RHEL/CentOS:** `/var/lib/pgsql/16/data/pgcluster`
> - **Debian/Ubuntu:** `/postgres/data/16/pgcluster`

```bash
# Create the stanza, then the first full backup (on the backup node)
sudo -iu postgres pgbackrest --stanza=pgcluster stanza-create
sudo -iu postgres pgbackrest --stanza=pgcluster --type=full backup
sudo -iu postgres pgbackrest --stanza=pgcluster info
```

> **Rebuilt the database?** A re-bootstrapped cluster has a new system-id, and `stanza-create`, `backup` and `check` fail with `do not match the database` because the repository still holds the old stanza. Play 05 stops with that message instead of reporting success. If this repository really belongs to the rebuilt cluster, run `sudo -iu postgres pgbackrest --stanza=pgcluster stanza-upgrade` once on the backup node (the old backups stay in the repository under the previous db-id), then take the backup. Do not delete the repository without looking at it first.

> When you run pgBackRest (play 05), it re-enables `archive_mode` and sets the `archive_command` to `pgbackrest --stanza=pgcluster archive-push …/pg_wal/%f` (and `restore_command` to `pgbackrest … archive-get`). Archiving must be enabled **before** the first backup for a complete PITR chain.

### Phase 5b — Backup verification timers (optional but recommended)

Playbook 05 deploys two weekly jobs, both from `files/pgbackrest_restore_test.sh`. The same file runs in two modes because the **backup node cannot restore** (its `pgbackrest.conf` lists the PG nodes as remote hosts and it has no PostgreSQL binaries).

**On the backup node** (`MODE=verify`: checksums and WAL archive of the repository), as root:

```bash
install -m 0755 files/pgbackrest_restore_test.sh /usr/local/sbin/pgbackrest_restore_test.sh

cat > /etc/systemd/system/pgbackrest-restore-test.service <<'UNIT'
[Unit]
Description=pgBackRest repository verification
[Service]
Type=oneshot
User=postgres
Environment=STANZA=pgcluster
Environment=MODE=verify
ExecStart=/usr/local/sbin/pgbackrest_restore_test.sh
TimeoutStartSec=4h
UNIT

cat > /etc/systemd/system/pgbackrest-restore-test.timer <<'UNIT'
[Unit]
Description=Weekly pgBackRest repository verification
[Timer]
OnCalendar=Sun *-*-* 05:00:00
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload && systemctl enable --now pgbackrest-restore-test.timer
```

**On each PG node** (`MODE=restore`: restore the newest backup into a scratch directory, start it on a private socket, `SELECT 1`, delete it). The script exits 0 without doing anything on the primary, and fails if the filesystem lacks room for a second copy of the data:

```bash
install -m 0755 files/pgbackrest_restore_test.sh /usr/local/sbin/pgbackrest_restore_test.sh

cat > /etc/systemd/system/pgbackrest-restore-test.service <<'UNIT'
[Unit]
Description=pgBackRest restore test (latest backup into a scratch directory)
[Service]
Type=oneshot
User=postgres
Environment=STANZA=pgcluster
Environment=MODE=restore
Environment=PG_BIN=/usr/lib/postgresql/16/bin
ExecStart=/usr/local/sbin/pgbackrest_restore_test.sh
TimeoutStartSec=4h
Nice=10
IOSchedulingClass=idle
UNIT

cat > /etc/systemd/system/pgbackrest-restore-test.timer <<'UNIT'
[Unit]
Description=Weekly pgBackRest restore test
[Timer]
OnCalendar=Sun *-*-* 05:00:00
RandomizedDelaySec=1h
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload && systemctl enable --now pgbackrest-restore-test.timer
```

`PG_BIN` is `/usr/pgsql-16/bin` on RHEL-family hosts. Run once to check: `systemctl start pgbackrest-restore-test.service; journalctl -u pgbackrest-restore-test`.

### Phase 6a — Configuration drift check (PG nodes, optional)

Playbook 06 installs a daily report-only comparison of the live Patroni DCS against the Step 0 derived values. By hand, on each PG node:

```bash
install -d /etc/patroni && install -m 0640 -o postgres derived.json /etc/patroni/derived.json   # the Step 0 output
install -m 0755 files/pg_config_drift.py /usr/local/sbin/pg_config_drift.py

cat > /etc/systemd/system/pg-config-drift.service <<'UNIT'
[Unit]
Description=Compare live Patroni/PostgreSQL settings with derived configuration
[Service]
Type=oneshot
User=postgres
ExecStart=/usr/local/sbin/pg_config_drift.py
UNIT

cat > /etc/systemd/system/pg-config-drift.timer <<'UNIT'
[Unit]
Description=Daily configuration drift check
[Timer]
OnCalendar=*-*-* 04:15:00
Persistent=true
[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload && systemctl enable --now pg-config-drift.timer
```

A drifted value makes the unit fail (exit 1; exit 2 = check could not run). It never changes the DCS or restarts anything.

### Read-only checks (what playbook 08 does)

Run these from a DB node as `postgres` whenever you want to confirm the cluster still matches the derived configuration. None of them changes anything.

```bash
# 1. Drift: live Patroni settings against derived.json (the Phase 6a script does this daily)
sudo -u postgres /usr/local/sbin/pg_config_drift.py

# 2. Pool sizing input: connectable non-template databases against pool_pairs used in Step 0
psql -X -At -h /var/run/postgresql -U postgres -d postgres \
  -c "select count(*) from pg_database where not datistemplate and datallowconn"
#    If it is higher than pool_pairs, re-run Step 0 with the larger value and redo the pgpool numbers.

# 3. Authentication: every login role should hold a SCRAM verifier (no rows = good)
psql -X -At -h /var/run/postgresql -U postgres -d postgres \
  -c "select rolname from pg_authid where rolcanlogin and rolpassword is not null and rolpassword not like 'SCRAM-SHA-256\$%' order by 1"
#    Roles listed here keep an MD5 hash; set their password again (ALTER ROLE ... PASSWORD) to convert it.

# 4. etcd certificates (only when etcd TLS is on): warns when one expires within 30 days
openssl x509 -checkend 2592000 -noout -in <etcd_cert_dir>/server.crt || echo "EXPIRES WITHIN 30 DAYS"
```

`<etcd_cert_dir>` is the `etcd_cert_dir` value from your variables.yaml.

### Pool sizing at pgpool time

Playbook 04 counts the connectable non-template databases on the primary and recomputes the pooling values before writing `pgpool.conf`. By hand: re-run Step 0 with `pool_pairs` set to that count (`psql -Atc "select count(*) from pg_database where datallowconn and not datistemplate"`) before filling the pgpool numbers.

---

## Phase 6 — PMM (backup node `.153` + PG nodes) — optional

> PMM is optional (play 07, which `site.yml` does not import). The playbook installs the `pmm-client` package (not `pmm3-client`).

#### RHEL / CentOS / Stream 9

```bash
# 1. On the backup node — run PMM Server as a Docker container
dnf install -y docker-ce docker-ce-cli
systemctl enable --now docker

# NOTE: the image listens on 8443 internally; map host 443 → container 8443
docker run -d --name pmm-server --restart always \
  -p 443:8443 -v pmm-data:/srv perconalab/pmm-server:3

# Wait 2-3 minutes, then change the default admin password
docker exec pmm-server change-admin-password YourNewPassword

# 2. On each PG node — install PMM Client
percona-release enable pmm3-client release
dnf install -y pmm-client percona-pg_stat_monitor16

# 3. Register each node with the server (retry until it succeeds)
pmm-admin config --server-insecure-tls \
  --server-url=https://admin:YourNewPassword@192.168.122.153:443 --force

# 4. Add PostgreSQL monitoring (repeat on each node)
pmm-admin add postgresql --username=pmm --password=CHANGE_ME --skip-connection-check

# 5. Browse to https://192.168.122.153:443 and watch the dashboards!
```

#### Debian / Ubuntu

```bash
# 1. On the backup node — run PMM Server as a Docker container
apt update && apt install -y docker.io
systemctl enable --now docker

# NOTE: the image listens on 8443 internally; map host 443 → container 8443
docker run -d --name pmm-server --restart always \
  -p 443:8443 -v pmm-data:/srv perconalab/pmm-server:3

# Wait 2-3 minutes, then change the default admin password
docker exec pmm-server change-admin-password YourNewPassword

# 2. On each PG node — install PMM Client
percona-release enable pmm3-client release
apt update && apt install -y pmm-client
# Note: percona-pg-stat-monitor16 is NOT available on Debian/Ubuntu — skip it

# 3. Register each node with the server (retry until it succeeds)
pmm-admin config --server-insecure-tls \
  --server-url=https://admin:YourNewPassword@192.168.122.153:443 --force

# 4. Add PostgreSQL monitoring (repeat on each node)
pmm-admin add postgresql --username=pmm --password=CHANGE_ME --skip-connection-check

# 5. Browse to https://192.168.122.153:443 and watch the dashboards!
```

> 🔥 If the PG nodes cannot reach `https://192.168.122.153:443`, open the firewall on the backup node:
> - **RHEL:** `firewall-cmd --permanent --add-port=443/tcp && firewall-cmd --reload`
> - **Debian:** `ufw allow 443/tcp`
> and add an iptables FORWARD rule for Docker if needed.

---

## Further Reading

- [Quick Start](../getting-started/quick-start.md) — the automated equivalent of all these phases
- [Repository Contents](repository-contents.md) — where each piece lives in the playbooks
- [Operations Guide](../operations/operations.md) — daily commands after deployment
- [Troubleshooting](../troubleshooting/troubleshooting.md) — common issues (especially the Debian pgpool trap)