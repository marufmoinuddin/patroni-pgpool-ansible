# Making the Patroni + pgpool-II Cluster Telco-Grade: Step-by-Step Improvement Plan

Prepared December 9, 2026. Based on the author's published guide for this stack; the repository itself could not be opened, so check every step against your actual playbooks.

## 0. How to use this plan

The starting point is a 3-node design where every DB node runs PostgreSQL 16, Patroni, etcd and pgpool-II, replication is asynchronous, and one backup node holds a single full backup. The goal is a design you can defend for high-volume, low-tolerance telco workloads, built and tested by one engineer with a lab.

Ground rules:

- Work in phase order. Each phase ends with a gate; do not continue until it passes.
- Change one thing at a time and re-run the same baseline test, so you know what helped or hurt.
- Build the lab on production-class storage and network. Disk latency and network jitter decide HA behavior far more than CPU does.
- Every number below is a starting point. Replace it with what your own measurements show. Hardware-dependent values are computed from CPU core count and RAM by the sizing role in section 6; the figures elsewhere are examples for a 16-core, 64 GB node.

Honest ceiling: PostgreSQL with Patroni has a single writer, and a hard-crash failover realistically lands in the 15-30 second range. If your requirement is sub-5-second failover, or more write throughput than one NVMe-backed primary can sustain, tuning will not get you there. See section 13.

## 1. Target architecture

| Layer | Today | Target |
| --- | --- | --- |
| Consensus store | etcd on the DB nodes, plain HTTP | 3 dedicated etcd nodes on fast disks, TLS with client certificates |
| Replication | Asynchronous | Patroni synchronous mode, 1 sync standby, failsafe mode on |
| Failover timing | ttl 30 / loop\_wait 10 / retry\_timeout 10 | 20 / 5 / 5, validated by testing |
| Access layer | pgpool-II + watchdog + bash glue scripts | HAProxy checking Patroni's REST API, PgBouncer on each DB node, keepalived VIP (or BGP) |
| Backup | One node, one full backup retained | Repo host plus offsite S3-compatible repo, 2+ fulls, async archiving, restore drills |
| DR | None | Patroni standby cluster in a second site |
| Security | No TLS on etcd or pgpool, plaintext secrets, broad pg\_hba | TLS everywhere, secrets in Vault, least-privilege roles, audit logging |
| Monitoring | Optional PMM | Prometheus, Alertmanager, Grafana, plus a canary writer |

Node plan: 3 DB nodes (bare metal or high-performance VMs, spread across racks or power feeds), 3 small etcd nodes (ideally in separate failure domains), 2 load-balancer nodes, 1 backup repo host plus offsite storage, and later a mirror of the DB tier in a DR site.

```
apps -> VIP:5000 (HAProxy x2, keepalived)
          -> PgBouncer :6432 on db1 / db2 / db3 -> local PostgreSQL :5432
Patroni on each DB node <-> etcd x3 (dedicated, TLS)
HAProxy health checks -> Patroni REST :8008 (/primary, /replica)
```

## 2. Phase 0: Requirements and baseline (weeks 1-2)

1. Write a one-page requirements sheet: RPO per data class (for example charging or ledger data 0, CDRs a few seconds, reporting minutes), RTO for a node crash and for a site loss, peak and burst TPS, p99 latency target, connection counts per application, daily data growth, retention, and the yearly downtime budget.
2. Classify tables and workloads. Anything that must never be lost stays on synchronous commit. Bulk or low-value writes can use `SET LOCAL synchronous_commit = local` per transaction.
3. Build a lab with the same storage class, NIC speed and OS as production.
4. Baseline the current design: run pgbench (and later a replay of your real queries), and time a failover using the canary writer from section 9. Record TPS, p99 latency, failover duration and the client-visible write gap.

**Gate:** requirements sheet signed off and baseline numbers saved.

## 3. Phase 1: Dedicated, secured etcd (week 3)

Why: etcd is latency-sensitive. Sharing disks and CPU with a busy database causes missed heartbeats and spurious failovers, and today a single node failure removes a primary and an etcd member at once.

1. Provision 3 hosts with 2-4 vCPU, 4-8 GB RAM and a dedicated SSD or NVMe volume for the data directory. Run nothing heavy on them. Put them in different racks or failure domains.
2. Create an internal CA (step-ca, Vault PKI or cfssl) and issue server, peer and client certificates.
3. Install a pinned etcd 3.5+ release and start it with these options:

```
--cert-file --key-file --trusted-ca-file --client-cert-auth
--peer-cert-file --peer-key-file --peer-trusted-ca-file --peer-client-cert-auth
--auto-compaction-mode=periodic --auto-compaction-retention=1h
--quota-backend-bytes=8589934592
--heartbeat-interval=100 --election-timeout=1000
```

4. Migrate without rebuilding the Patroni cluster. Add the new etcd members to the existing etcd cluster one at a time (`etcdctl member add`, start with initial-cluster-state set to existing). Update the `hosts` list in Patroni on every node and reload. Then remove the old co-located members one at a time. While enabling TLS on a live cluster, listen on both http and https during the transition, then drop http.
5. Point Patroni at the new cluster:

```yaml
etcd3:
  hosts: etcd1:2379,etcd2:2379,etcd3:2379
  protocol: https
  cacert: /etc/patroni/tls/ca.crt
  cert: /etc/patroni/tls/client.crt
  key: /etc/patroni/tls/client.key
```

**Gate:** `etcdctl endpoint health --cluster` is clean, WAL fsync p99 stays under 10 ms (metric `etcd_disk_wal_fsync_duration_seconds`), and stopping any one etcd node does not disturb the database.

## 4. Phase 2: Patroni tuning, synchronous replication, failsafe (weeks 3-4)

Apply with `patronictl edit-config`:

```yaml
ttl: 20
loop_wait: 5
retry_timeout: 5
maximum_lag_on_failover: 1048576
synchronous_mode: true
synchronous_node_count: 1
failsafe_mode: true
postgresql:
  use_pg_rewind: true
  use_slots: true
  parameters:
    synchronous_commit: 'on'
    wal_log_hints: 'on'
    max_slot_wal_keep_size: 100GB
```

What each piece does:

- **Timing:** keep `loop_wait + 2 x retry_timeout <= ttl` (5 + 10 = 15, within 20). Expect a hard-crash failover in roughly the low-to-mid twenties of seconds; measure it. Patroni enforces minimum values (check the docs for your version), and going lower is only safe if tests show no spurious failovers on your network.
- **Synchronous mode:** Patroni only promotes the synchronous standby, so acknowledged commits survive. In the default mode the primary falls back to asynchronous when no sync standby exists, which opens an RPO window. `synchronous_mode_strict: true` blocks writes instead. Use strict for ledger-type data; otherwise stay non-strict and alert on 'no sync standby'. Each commit now waits for a replica flush, so keep replicas within 1-2 ms round-trip.
- **Failsafe mode:** if etcd becomes unreachable, the primary keeps running as long as it can still reach all other members through the REST API, instead of demoting. This reduces the etcd write-availability risk.
- **max\_slot\_wal\_keep\_size:** stops a dead replica's slot from filling the primary's disk. Size it below your free WAL space (the sizing role in section 6 derives it from the WAL volume size); a replica that exceeds it needs `patronictl reinit`.

Watchdog and REST API:

1. Use a hardware watchdog (iTCO, IPMI, or the virtual i6300esb on VMs) and set `watchdog: mode: required` in production. Replace the world-writable (mode 0666) watchdog rule from the guide with a udev rule that sets the device owner to postgres and the mode to 0600.
2. Secure the REST API:

```yaml
restapi:
  listen: 0.0.0.0:8008
  connect_address: <node-ip>:8008
  certfile: /etc/patroni/tls/server.pem
  keyfile: /etc/patroni/tls/server.key
  cafile: /etc/patroni/tls/ca.crt
  verify_client: required
  allowlist: [10.0.1.0/24]
  authentication:
    username: patroni
    password: <from Vault>
```

With `verify_client: required`, HAProxy health checks must present a client certificate (shown in section 5).

**Gate:** kill the primary 20 times under load with the canary writer running: zero acknowledged commits lost, no split-brain, failover time recorded.

## 5. Phase 3: Replace pgpool-II with HAProxy + PgBouncer (weeks 5-6)

Why: Patroni becomes the only failover authority. You delete the failover script, the follow-master script, the reattach timer, the role-signal callback and the pgpool watchdog, which removes a large amount of custom bash and the fixed 64-session ceiling that comes from `num_init_children = 64`.

Design: PgBouncer runs on each DB node and talks to local PostgreSQL over the unix socket, so it always follows that node's role. HAProxy on two LB nodes exposes port 5000 (primary) and 5001 (replicas) and checks Patroni's REST API. Applications connect to the VIP.

**Step 1, PgBouncer** (`/etc/pgbouncer/pgbouncer.ini`):

```ini
[databases]
* = host=/var/run/postgresql port=5432

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = 6432
auth_type = scram-sha-256
auth_user = pgbouncer_auth
auth_query = SELECT usename, passwd FROM pgbouncer.get_auth($1)
pool_mode = transaction
max_client_conn = 5000
default_pool_size = 40
reserve_pool_size = 10
reserve_pool_timeout = 3
query_wait_timeout = 10
server_idle_timeout = 300
max_prepared_statements = 200
so_reuseport = 1
client_tls_sslmode = require
client_tls_key_file = /etc/pgbouncer/tls/server.key
client_tls_cert_file = /etc/pgbouncer/tls/server.crt
```

Create the auth function once on the primary (it replicates to the standbys). Set `auth_dbname` if it lives in a specific database:

```sql
CREATE ROLE pgbouncer_auth LOGIN PASSWORD 'from-vault';
CREATE SCHEMA pgbouncer;
CREATE FUNCTION pgbouncer.get_auth(p_user text)
RETURNS TABLE(usename name, passwd text) LANGUAGE sql SECURITY DEFINER AS
$$ SELECT usename, passwd FROM pg_catalog.pg_shadow WHERE usename = p_user $$;
REVOKE ALL ON FUNCTION pgbouncer.get_auth(text) FROM PUBLIC;
GRANT USAGE ON SCHEMA pgbouncer TO pgbouncer_auth;
GRANT EXECUTE ON FUNCTION pgbouncer.get_auth(text) TO pgbouncer_auth;
```

Pool sizing: the sum of server connections across all PgBouncer pools must stay below PostgreSQL `max_connections` minus a reserve; the sizing role in section 6 sets this to 3 active backends per CPU core by default. Values in double braces in the PgBouncer and HAProxy snippets are rendered by that role. PgBouncer is single-threaded, so for high query rates run several instances with `so_reuseport` as systemd template units. Transaction pooling does not keep session state (SET, advisory locks, LISTEN, temp tables, WITH HOLD cursors); give applications that need these a second, session-mode pool on another port.

**Step 2, HAProxy:**

```
global
  maxconn 20000
defaults
  mode tcp
  timeout connect 3s
  timeout client 30m
  timeout server 30m
  option tcpka

listen pg_primary
  bind *:5000
  option httpchk GET /primary
  http-check expect status 200
  default-server inter 1s fall 2 rise 2 on-marked-down shutdown-sessions check-ssl ca-file /etc/haproxy/ca.crt crt /etc/haproxy/client.pem port 8008
  server db1 10.0.1.11:6432 check
  server db2 10.0.1.12:6432 check
  server db3 10.0.1.13:6432 check

listen pg_replicas
  bind *:5001
  balance leastconn
  option httpchk GET /replica?lag=1MB
  http-check expect status 200
  default-server inter 1s fall 2 rise 2 on-marked-down shutdown-sessions check-ssl ca-file /etc/haproxy/ca.crt crt /etc/haproxy/client.pem port 8008
  server db1 10.0.1.11:6432 check
  server db2 10.0.1.12:6432 check
  server db3 10.0.1.13:6432 check
```

Notes: `shutdown-sessions` drops connections to a node the moment it stops being primary, so clients never hold a stale session on a demoted node. If you leave the REST API on plain HTTP, remove the `check-ssl`, `ca-file` and `crt` options. Add a third listener on port 5002 that forwards straight to PostgreSQL on 5432 (same /primary check) for replication traffic from a DR site, because PgBouncer does not proxy replication.

Health-check gap: HAProxy checks Patroni on 8008, not PgBouncer on 6432, so a dead PgBouncer would still receive traffic. Fix it with a tiny local check service (systemd socket or xinetd) that returns HTTP 200 only when Patroni's /primary returns 200 and a psql connection to PgBouncer's admin console (`SHOW VERSION`) succeeds, then point the `port` option at it. Also set `Restart=always` on the PgBouncer unit.

**Step 3, the VIP:** run keepalived on both LB nodes with a track script (a one-line script that runs `pidof haproxy`):

```
vrrp_script chk_haproxy {
  script /usr/local/bin/chk_haproxy.sh
  interval 2
  fall 2
  rise 2
}
vrrp_instance VI_1 {
  state BACKUP
  interface eth0
  virtual_router_id 51
  priority 100
  advert_int 1
  virtual_ipaddress {
    10.0.1.100/24
  }
  track_script {
    chk_haproxy
  }
}
```

Use priority 90 on the second LB. If your network is L3 (common in telco fabrics), use BGP instead of VRRP: advertise the VIP from each LB with FRR, BIRD or ExaBGP, and withdraw it when the local health check fails.

**Step 4, application side:** you can skip the VIP entirely with multi-host connection strings, for example `postgresql://db1:6432,db2:6432,db3:6432/app?target_session_attrs=read-write&connect_timeout=3` (JDBC: `targetServerType=primary`). Either way, applications must retry with backoff on connection resets and read-only errors, use idempotent writes, set TCP keepalives, a connection max lifetime and `statement_timeout`.

**Step 5, cutover:** run the new path beside pgpool on different ports, move one non-critical application, compare latency and error rates, then migrate the rest. Rollback is repointing the application. Afterwards stop pgpool, remove its scripts and drop the `pgpool_pcp` and `pgpool_admin` superuser roles.

If you cannot replace pgpool: keep Patroni as the sole failover authority, size `num_init_children` to peak concurrent clients, keep PostgreSQL `max_connections` at or above `num_init_children x max_pool` plus a reserve, load-test failover, and accept that you own the glue scripts.

**Gate:** kill the primary under load; clients reconnect through the VIP with no manual step; PgBouncer waiting clients stay at 0 at target load; throughput meets target.

## 6. Phase 4: PostgreSQL and OS tuning (weeks 6-7)

Nothing in this phase is typed by hand. A `pg_sizing` role reads each host's CPU core count and RAM from Ansible facts and computes the settings, so one playbook gives correct values on an 8-core, 32 GB lab node and a 64-core, 512 GB production node. Layout rules still apply: separate NVMe volumes for data and WAL, XFS with noatime, transparent huge pages off, huge pages on for PostgreSQL.

**How the values are derived**

- **Cluster-wide settings use the smallest node.** Replicas must accept the primary's `max_connections` and `max_worker_processes`, so PostgreSQL parameters are computed from the minimum cores and RAM across the DB group. Kernel, PgBouncer, HAProxy and pgBackRest settings use each host's own facts.
- **Two inputs describe the workload, not the hardware, and you set them:** `pg_pool_count` (database and user pairs going through PgBouncer) and `pg_max_client_conn`.
- **Everything is overridable.** Define the same variable in group\_vars for the DB group or in host\_vars and it wins over the computed value. For containers or cgroup-limited VMs, whose facts show the host rather than the limit, set `sz_cores_override` and `sz_ram_mb_override`.
- **Hardware in a tier should match.** The role fails if DB nodes differ by more than 10% in cores or RAM.

Notation: C = CPU cores, R = RAM in MB, S = shared\_buffers, B = 3 x C (the active-connection budget). Examples assume `pg_pool_count = 4`, `pg_max_client_conn = 5000` and an 800 GB WAL volume.

**PostgreSQL parameters** (applied through the Patroni DCS):

| Parameter | Formula | 16 cores, 64 GB | 64 cores, 512 GB |
| --- | --- | --- | --- |
| max\_connections | max(100, B + 50) | 100 | 242 |
| shared\_buffers | min(25% of R, 64 GB) | 16384 MB | 65536 MB |
| effective\_cache\_size | 65% of R | 42598 MB | 340787 MB |
| work\_mem | clamp((R - S) x 0.2 / (B x 3), 4, 256) MB | 68 MB | 159 MB |
| maintenance\_work\_mem | clamp(5% of R, 64, 2048) MB | 2048 MB | 2048 MB |
| wal\_buffers | clamp(2% of S, 16, 64) MB | 64 MB | 64 MB |
| max\_worker\_processes | max(C + 4, 8) | 20 | 68 |
| max\_parallel\_workers | max(C / 2, 2) | 8 | 32 |
| max\_parallel\_workers\_per\_gather | clamp(C / 8, 1, 4) | 2 | 4 |
| max\_parallel\_maintenance\_workers | clamp(C / 4, 2, 8) | 4 | 8 |
| autovacuum\_max\_workers | clamp(C / 4, 3, 10) | 4 | 10 |
| random\_page\_cost, effective\_io\_concurrency | By storage type: nvme 1.1 and 200, ssd 1.1 and 100, hdd 4.0 and 2 | 1.1, 200 | 1.1, 200 |
| max\_wal\_size, min\_wal\_size | clamp(25% of WAL volume, 4, 64) GB; min is max / 4 | 64 GB, 16 GB | 64 GB, 16 GB |
| max\_slot\_wal\_keep\_size | 40% of WAL volume | 320 GB | 320 GB |

**Outside PostgreSQL** (per host, from that host's own facts):

| Setting | Formula | 16 cores, 64 GB | 64 cores, 512 GB |
| --- | --- | --- | --- |
| PgBouncer instances (so\_reuseport) | clamp(C / 8, 1, 4) | 2 | 4 |
| PgBouncer default\_pool\_size | max(4, B / (pg\_pool\_count x instances x 1.25)) | 4 | 9 |
| PgBouncer reserve\_pool\_size | max(2, default\_pool\_size / 4) | 2 | 2 |
| PgBouncer LimitNOFILE | max\_client\_conn + pool size x pg\_pool\_count + 1024 | 6040 | 6060 |
| HAProxy maxconn (LB node) | min(40% of R x 1024 / 64, 200000) | 8 GB LB: 52428 | 32 GB LB: 200000 |
| pgBackRest process-max | max(2, C / 4) | 4 | 16 |
| vm.nr\_hugepages | S x 1.15 / 2 + 64 (2 MB pages) | 9485 | 37748 |
| vm.dirty\_background\_bytes, vm.dirty\_bytes | clamp(R / 256, 64, 256) MB, and 4 x that | 256 MB, 1024 MB | 256 MB, 1024 MB |

Not scaled on purpose: Patroni `ttl`, `loop_wait` and `retry_timeout`, checkpoint timing, etcd quota and heartbeat settings, TLS and timeouts. They depend on the network, the failover target and the workload, not on cores or RAM.

**The sizing variables.** Tunables you may change (the DB group is assumed to be named `db`; change it to match your inventory):

```yaml
# group_vars/all/sizing_inputs.yml
pg_storage_type: nvme           # nvme | ssd | hdd
pg_pool_per_core: 3             # active server connections per CPU core
pg_pool_count: 4                # database and user pairs going through PgBouncer
pg_max_client_conn: 5000        # per PgBouncer instance (workload, not hardware)
pg_shared_buffers_pct: 25
pg_shared_buffers_cap_mb: 65536
pg_wal_volume_mount: /pgwal
```

The formulas live in group\_vars so every role and host can use them. Ansible evaluates variables lazily, so they may reference each other, but facts for all DB nodes must be gathered first (the default at play start). If you see string-versus-integer errors, add `| int` or enable native Jinja types with `ANSIBLE_JINJA2_NATIVE=true`.

```yaml
# group_vars/all/sizing.yml (computed, do not edit)
sz_cores: "{{ sz_cores_override | default(groups['db'] | map('extract', hostvars, 'ansible_processor_vcpus') | map('int') | min) }}"
sz_ram_mb: "{{ sz_ram_mb_override | default(groups['db'] | map('extract', hostvars, 'ansible_memtotal_mb') | map('int') | min) }}"
sz_wal_gb: "{{ ((groups['db'] | map('extract', hostvars, 'sz_wal_bytes') | map('int') | min) / 1073741824) | int }}"
sz_host_cores: "{{ ansible_processor_vcpus }}"
sz_host_ram_mb: "{{ ansible_memtotal_mb }}"
sz_conn_budget: "{{ [sz_cores * pg_pool_per_core, 8] | max }}"

pg_max_connections: "{{ [sz_conn_budget + 50, 100] | max }}"
pg_shared_buffers_mb: "{{ [(sz_ram_mb * pg_shared_buffers_pct / 100) | int, pg_shared_buffers_cap_mb] | min }}"
pg_effective_cache_size_mb: "{{ (sz_ram_mb * 0.65) | int }}"
pg_work_mem_mb: "{{ [[((sz_ram_mb - pg_shared_buffers_mb) * 0.2 / (sz_conn_budget * 3)) | int, 4] | max, 256] | min }}"
pg_maintenance_work_mem_mb: "{{ [[(sz_ram_mb * 0.05) | int, 64] | max, 2048] | min }}"
pg_wal_buffers_mb: "{{ [[(pg_shared_buffers_mb * 0.02) | int, 16] | max, 64] | min }}"
pg_max_worker_processes: "{{ [sz_cores + 4, 8] | max }}"
pg_max_parallel_workers: "{{ [(sz_cores / 2) | int, 2] | max }}"
pg_max_parallel_per_gather: "{{ [[(sz_cores / 8) | int, 1] | max, 4] | min }}"
pg_max_parallel_maintenance: "{{ [[(sz_cores / 4) | int, 2] | max, 8] | min }}"
pg_autovacuum_workers: "{{ [[(sz_cores / 4) | int, 3] | max, 10] | min }}"
pg_random_page_cost: "{{ {'nvme': 1.1, 'ssd': 1.1, 'hdd': 4.0}[pg_storage_type] }}"
pg_effective_io_concurrency: "{{ {'nvme': 200, 'ssd': 100, 'hdd': 2}[pg_storage_type] }}"
pg_max_wal_size_gb: "{{ [[(sz_wal_gb * 0.25) | int, 4] | max, 64] | min }}"
pg_min_wal_size_gb: "{{ [(pg_max_wal_size_gb | int / 4) | int, 1] | max }}"
pg_slot_keep_gb: "{{ (sz_wal_gb * 0.4) | int }}"

pgb_instances: "{{ [[(sz_host_cores | int / 8) | int, 1] | max, 4] | min }}"
pgb_default_pool_size: "{{ [(sz_conn_budget / (pg_pool_count * pgb_instances * 1.25)) | int, 4] | max }}"
pgb_reserve_pool_size: "{{ [(pgb_default_pool_size / 4) | int, 2] | max }}"
pgb_nofile: "{{ pg_max_client_conn + pgb_default_pool_size * pg_pool_count + 1024 }}"
haproxy_maxconn: "{{ [(sz_host_ram_mb | int * 0.4 * 1024 / 64) | int, 200000] | min }}"
pgbr_process_max: "{{ [(sz_host_cores | int / 4) | int, 2] | max }}"

os_hugepages: "{{ ((pg_shared_buffers_mb * 1.15 / 2) | round(0, 'ceil') | int) + 64 }}"
os_dirty_background_mb: "{{ [[(sz_host_ram_mb | int / 256) | int, 64] | max, 256] | min }}"
os_sysctl:
  vm.nr_hugepages: "{{ os_hugepages }}"
  vm.dirty_background_bytes: "{{ os_dirty_background_mb | int * 1048576 }}"
  vm.dirty_bytes: "{{ os_dirty_background_mb | int * 4194304 }}"
  vm.swappiness: 1
  net.core.somaxconn: 4096
```

**The sizing role** (`roles/pg_sizing`, run on the DB nodes after Patroni is installed). It records each node's WAL volume size, refuses unsafe results, sets kernel parameters and pushes the cluster-wide values to the DCS:

```yaml
# roles/pg_sizing/tasks/main.yml
- name: Record this host's WAL volume size (200 GB if the mount is missing)
  ansible.builtin.set_fact:
    sz_wal_bytes: "{{ (ansible_mounts | selectattr('mount', 'equalto', pg_wal_volume_mount) | map(attribute='size_total') | list + [214748364800]) | first }}"

- name: Refuse DB nodes more than 10 percent apart
  ansible.builtin.assert:
    that:
      - (groups['db'] | map('extract', hostvars, 'ansible_processor_vcpus') | map('int') | max) <= sz_cores * 1.1
      - (groups['db'] | map('extract', hostvars, 'ansible_memtotal_mb') | map('int') | max) <= sz_ram_mb * 1.1
  run_once: true

- name: Refuse PgBouncer pools that could exceed max_connections
  ansible.builtin.assert:
    that:
      - pgb_instances * pg_pool_count * (pgb_default_pool_size + pgb_reserve_pool_size) <= pg_max_connections - 30

- name: Refuse memory settings that could exhaust RAM
  ansible.builtin.assert:
    that:
      - pg_shared_buffers_mb + sz_conn_budget * pg_work_mem_mb * 3 + pg_autovacuum_workers * pg_maintenance_work_mem_mb <= sz_ram_mb * 0.8

- name: Apply kernel settings
  ansible.posix.sysctl:
    name: "{{ item.key }}"
    value: "{{ item.value }}"
    sysctl_file: /etc/sysctl.d/90-postgres.conf
    reload: true
  loop: "{{ os_sysctl | dict2items }}"

- name: Render cluster-wide PostgreSQL parameters
  ansible.builtin.template:
    src: patroni_dynamic.yml.j2
    dest: /etc/patroni/dynamic_params.yml
    owner: postgres
    mode: '0640'
  register: sz_params
  run_once: true
  delegate_to: "{{ groups['db'][0] }}"

- name: Apply them to the Patroni DCS when they changed
  ansible.builtin.command: >
    patronictl -c /etc/patroni/patroni.yml edit-config
    --apply-file /etc/patroni/dynamic_params.yml --force
  become: true
  become_user: postgres
  when: sz_params.changed
  run_once: true
  delegate_to: "{{ groups['db'][0] }}"
```

```yaml
# roles/pg_sizing/templates/patroni_dynamic.yml.j2
postgresql:
  parameters:
    max_connections: {{ pg_max_connections }}
    max_worker_processes: {{ pg_max_worker_processes }}
    shared_buffers: {{ pg_shared_buffers_mb }}MB
    effective_cache_size: {{ pg_effective_cache_size_mb }}MB
    work_mem: {{ pg_work_mem_mb }}MB
    maintenance_work_mem: {{ pg_maintenance_work_mem_mb }}MB
    wal_buffers: {{ pg_wal_buffers_mb }}MB
    max_parallel_workers: {{ pg_max_parallel_workers }}
    max_parallel_workers_per_gather: {{ pg_max_parallel_per_gather }}
    max_parallel_maintenance_workers: {{ pg_max_parallel_maintenance }}
    autovacuum_max_workers: {{ pg_autovacuum_workers }}
    random_page_cost: {{ pg_random_page_cost }}
    effective_io_concurrency: {{ pg_effective_io_concurrency }}
    max_wal_size: {{ pg_max_wal_size_gb }}GB
    min_wal_size: {{ pg_min_wal_size_gb }}GB
    max_slot_wal_keep_size: {{ pg_slot_keep_gb }}GB
    huge_pages: try
```

The PgBouncer and HAProxy templates use the variables directly: `max_client_conn`, `default_pool_size` and `reserve_pool_size` in `pgbouncer.ini.j2`, `LimitNOFILE={{ pgb_nofile }}` in the PgBouncer systemd drop-in, one `pgbouncer@N` unit for each number in `range(pgb_instances)`, and `maxconn {{ haproxy_maxconn }}` in `haproxy.cfg.j2`. pgBackRest uses `process-max={{ pgbr_process_max }}`.

**Applying and restarting.** Cluster-wide values go into the Patroni DCS, so they reach every node together. Parameters that need a restart (`shared_buffers`, `max_connections`, `max_worker_processes`, `autovacuum_max_workers`, `huge_pages`) show as pending restart in `patronictl list`. Restart one node at a time (`patronictl restart <cluster> <member> --pending`), not the whole cluster at once. When raising `max_connections` or `max_worker_processes`, restart replicas first, then switch over and restart the old primary; when lowering them, restart the primary side first. Apply `vm.nr_hugepages` before the restart and confirm with `grep HugePages_Total /proc/meminfo`; allocation can fail on a fragmented, long-running host, so do it at boot or on a drained node. The template starts with `huge_pages: try`; once `postgres -C shared_memory_size_in_huge_pages` (PostgreSQL 15 and later) confirms the formula leaves enough pages, switch it to `on`.

**Guard rails.**

- Re-run the playbook after any CPU or RAM change. A nightly run with `--check --diff` shows drift between the hardware and the configuration.
- The role refuses mismatched nodes, PgBouncer pools that could exceed `max_connections`, and memory settings that could exceed 80% of RAM. It fails the run instead of writing a risky config.
- The formulas are starting points. Validate them with the Phase 0 baseline and the 24-hour soak below; if a measurement disagrees, change an input or a formula, not a hand-edited config file.

Fixed OS settings that do not depend on hardware: `vm.swappiness=1`, I/O scheduler `none` on NVMe, CPU governor `performance`, a `nofile` limit of 65535 or more for PostgreSQL, `net.core.somaxconn=4096` and chrony for time sync. The role renders `vm.nr_hugepages`, `vm.dirty_background_bytes` and `vm.dirty_bytes` from the tables above, so writeback stays steady at any RAM size.

Schema habits for CDR-style data: partition by time (declarative partitioning with pg\_partman), drop old partitions instead of running big DELETEs, ingest with COPY or multi-row inserts, keep ingest tables lightly indexed, use BRIN indexes on time-ordered columns, and set `statement_timeout` per role.

**Gate:** against the baseline, throughput and p99 improve or hold, and a 24-hour soak shows stable checkpoints, no vacuum backlog and no bloat growth. On every node, the running values (SHOW shared\_buffers, SHOW max\_connections, HugePages\_Total in /proc/meminfo) match what the sizing role rendered, for each hardware profile you run.

## 7. Phase 5: Security hardening (weeks 7-8)

1. **Certificates:** one internal CA, per-service certificates with SANs, 90-day lifetimes, automated renewal, and a tested reload for each service (`patronictl reload`, PostgreSQL reload, `systemctl reload haproxy`, PgBouncer `RELOAD`). Alert on expiry under 30 days.
2. **PostgreSQL TLS and pg\_hba:** set `ssl = on`, `ssl_min_protocol_version = TLSv1.3` (TLSv1.2 if you have older clients) and `password_encryption = scram-sha-256`. Use `hostssl` rules only. Remove the guide's `trust` entry for replication on 127.0.0.1 and the 0.0.0.0/0 rules. Allow only the app subnets, LB nodes, DB nodes, backup host and DR source. PgBouncer connects over the unix socket, so allow `local` with scram-sha-256 for application roles. Example:

```
hostssl replication replicator 10.0.1.0/24 scram-sha-256
hostssl all app_rw 10.0.2.0/24 scram-sha-256
```

3. **Roles:** separate owner, migration, application read-write, application read-only and monitoring (`pg_monitor`) roles. No application or monitoring superusers. Run `REVOKE CREATE ON SCHEMA public FROM PUBLIC`.
4. **Secrets:** HashiCorp Vault (Ansible Vault at minimum), generated per environment and rotated. Use `no_log: true` on tasks that handle secrets. Nothing in the repo, shell history or logs. Plaintext files such as pool\_passwd and .pcppass disappear with pgpool.
5. **Audit:** pgaudit scoped to sensitive objects (`pgaudit.log = 'ddl, role, write'`; logging everything costs throughput), plus `log_connections` and `log_disconnections`. Ship logs to a central SIEM with tamper-resistant storage.
6. **OS:** CIS baseline checked with OpenSCAP, SELinux enforcing (or AppArmor), default-deny nftables with the allow-list below, SSH keys through a bastion with MFA, auditd, patching from an internal mirror in maintenance windows, LUKS disk encryption if policy requires. Remove Docker and the PMM server from DB nodes.
7. **Segmentation:** separate client-access, cluster (replication, etcd, Patroni) and management/backup networks or VRFs.
8. **Before go-live:** vulnerability scan and penetration test, with evidence mapping controls to your internal policy or standards.

Firewall allow-list:

| Flow | Ports |
| --- | --- |
| Applications to LB | 5000, 5001 (TCP) |
| LB to DB nodes | 6432 (PgBouncer), 8008 (Patroni REST), 5432 for the replication listener |
| DB to DB | 5432, 8008 |
| DB to etcd | 2379 |
| etcd to etcd | 2380 |
| LB to LB | VRRP (IP protocol 112) |
| DB to backup repo | 22 (SSH) or the pgBackRest TLS port |
| DR site to primary site | 5002 (replication listener on the LB) |

**Gate:** vulnerability scan clean, no `trust` rules, a secret scanner (for example gitleaks) finds nothing in the repo, and TLS verified end to end with `sslmode=verify-full`.

## 8. Phase 6: Backup and disaster recovery (weeks 8-9)

**Backup.** Two repositories (local repo host plus offsite S3-compatible storage), encryption, async archiving:

```ini
[global]
repo1-path=/var/lib/pgbackrest
repo1-retention-full=2
repo1-retention-diff=7
repo1-cipher-type=aes-256-cbc
repo1-cipher-pass=<from Vault>
repo2-type=s3
repo2-s3-endpoint=s3.example.internal
repo2-s3-bucket=pg-backups
repo2-s3-region=us-east-1
repo2-retention-full=4
compress-type=zst
process-max=8
start-fast=y
backup-standby=y
archive-async=y
spool-path=/var/spool/pgbackrest
archive-push-queue-max=200GB
```

Supply the S3 key and secret from Vault or an IAM role. Async archiving keeps WAL pushes off the commit path. `archive-push-queue-max` protects the primary's disk when a repository is unreachable, but once the queue limit is hit pgBackRest drops WAL, which creates a point-in-time-recovery gap. Alert well before that.

- Schedule a weekly full and a daily differential backup. Run `pgbackrest check` after every config change and `pgbackrest verify` weekly.
- Run a monthly restore drill to a scratch host, including recovery to a specific timestamp. The measured time is your real RTO.
- Alert if the last successful backup is older than 26 hours or `pg_stat_archiver.failed_count` increases.

**Disaster recovery.**

1. Build a second site with its own 3 etcd nodes and a DB tier able to carry production load.
2. Make it a Patroni standby cluster. In the DR cluster's configuration:

```yaml
standby_cluster:
  host: 10.0.1.100
  port: 5002
  primary_slot_name: dr_slot
  create_replica_methods: [basebackup]
```

Port 5002 is the direct replication listener from section 5. You can add a `restore_command` that reads from the pgBackRest S3 repo so the standby can catch up from archive after a long outage.

3. Cross-site replication is asynchronous, so RPO equals replication lag. Alert on it.
4. Make promotion a manual, documented decision. First confirm the old site is down or fenced so you never have two writable sites. Then remove the `standby_cluster` key with `patronictl edit-config`, then repoint applications (DNS or BGP). Decide in advance who may declare a disaster. Afterwards rebuild the old site as a standby (`pg_rewind` or `patronictl reinit`).
5. Optional: a delayed standby (`recovery_min_apply_delay`) gives a recovery window for logical mistakes such as a bad DELETE.
6. Drill quarterly and record RPO and RTO.

**Gate:** a restore drill finishes within RTO, and a DR promotion drill completes with measured RPO and RTO.

## 9. Phase 7: Observability and the canary writer (week 9)

Stack: Prometheus, Alertmanager and Grafana (PMM is fine if you prefer it). Exporters: node\_exporter, postgres\_exporter, Patroni's `/metrics` endpoint, etcd's `/metrics`, HAProxy's built-in Prometheus endpoint, a PgBouncer exporter and a pgBackRest exporter. Centralize logs.

| Alert | Condition |
| --- | --- |
| No leader | No Patroni leader for more than 10 s (page) |
| Leader flapping | More than 1 leader change in 15 min (page) |
| No sync standby | Sync standby count is 0 (page if strict mode, otherwise ticket) |
| Replication lag | Above your RPO budget |
| etcd | WAL fsync p99 above 10 ms, leader changes, DB size above 70% of quota, member down |
| Disk | Data or WAL volume above 80%, WAL retained by slots growing |
| Connections | PostgreSQL above 80% of max\_connections, PgBouncer waiting clients above 0 for 30 s |
| HAProxy | Primary backend has 0 healthy servers |
| Backups | Last success older than 26 h, archive failures |
| Wraparound | Oldest transaction ID age above 500 million |
| Certificates | Expiry under 30 days |
| Time | Clock offset above 100 ms |

**Canary writer.** This is the most useful tool in the whole plan: it measures what clients actually experience. Run it from a separate host during every test:

```bash
#!/bin/bash
export PGHOST=10.0.1.100 PGPORT=5000 PGUSER=canary PGDATABASE=canary
export PGSSLMODE=verify-full PGCONNECT_TIMEOUT=2
i=0
while true; do
  i=$((i+1))
  if printf 'INSERT INTO canary(id, ts) VALUES (%s, now());' $i | psql -qAt >/dev/null 2>&1; then
    echo $i $(date +%s.%N) >> acked.log
  else
    echo $i $(date +%s.%N) >> failed.log
  fi
  sleep 0.2
done
```

After a test, lost commits are the ids in `acked.log` that are missing from `SELECT id FROM canary` (compare the two sorted lists with `comm`). The client-visible write gap is the largest time difference between consecutive lines in `acked.log`.

Split-brain probe: once a second, connect directly to every DB node on 5432 and run `SELECT pg_is_in_recovery()`. More than one `f` at the same moment means two writable nodes.

## 10. Phase 8: Test campaign (weeks 10-12)

**Load tests first.** Sustain 1.5x expected peak TPS for 24-72 hours and 2x for bursts, using a realistic mix: replay your top queries from `pg_stat_statements` (pgreplay or a custom generator) plus CDR-style batch ingestion. Run backups, autovacuum and a switchover during the load. Record TPS, p50/p95/p99 latency, replication lag, checkpoint behavior, PgBouncer waiting clients, CPU and disk latency.

**Chaos matrix.** Run each with the canary writer and split-brain probe active:

| # | Scenario | How | Expected result |
| --- | --- | --- | --- |
| 1 | PostgreSQL crash on primary | kill -9 the postgres process | Patroni restarts it or fails over; no lost commits |
| 2 | Patroni crash on primary | kill -9 the patroni process | Watchdog fences the host; exactly one writable node |
| 3 | Primary power loss | BMC or hypervisor power-off | Failover within RTO; old node rejoins via pg\_rewind |
| 4 | Primary isolated | Firewall drop to etcd and replicas | Primary demotes or is fenced; never two writers |
| 5 | etcd quorum lost | Stop 2 of 3 etcd nodes | Primary stays up under failsafe mode; clean recovery |
| 6 | Sync standby dies | Stop its Patroni | Another standby becomes sync, or behavior matches your strict choice; alert fires |
| 7 | Degraded replication link | tc netem delay 50 ms, loss 1% | Commit latency rises as predicted; no flapping |
| 8 | Slow or full disk | dm-delay; fill WAL volume to 90% | Alerts fire first; recovery runbook works |
| 9 | LB node dies | Stop haproxy or keepalived | VIP moves in seconds; clients reconnect |
| 10 | PgBouncer crash | kill -9 pgbouncer | Health check pulls the node; systemd restarts it |
| 11 | Backup repo unreachable | Block the repo | Primary keeps writing; queue and alerts behave |
| 12 | Switchover under load | patronictl switchover | A few seconds of blip, zero loss |
| 13 | Rolling reboot or minor upgrade | One node at a time | No outage beyond the switchover blip |
| 14 | Clock step | chrony step of 5 s | No spurious failover |
| 15 | Site loss | Power off the primary site | DR promotion meets RTO; RPO measured |
| 16 | Certificate rotation | Reissue and reload everything | No outage |

**Acceptance criteria** (set yours from the Phase 0 sheet): hard-crash RTO within target in 50 consecutive runs; zero lost acknowledged commits for sync-protected data in every run; zero split-brain samples; killed node rejoins automatically within 10 minutes; every expected alert fired; restore drill within RTO. Repeat the whole campaign on production-class hardware before go-live and after any significant configuration change.

## 11. Automation quality (alongside every phase)

Since the project is Ansible-based, bring it up to the standard you need for a system you must trust:

1. Split into roles: sizing, hardening, etcd, postgres, patroni, pgbouncer, haproxy, keepalived, pgbackrest, monitoring. Keep separate inventories and group\_vars for lab, staging and production.
2. Replace shell heredocs with Jinja2 templates and validate before applying (`patroni --validate-config`, `haproxy -c -f`).
3. Make runs idempotent: a second run must report zero changes. Review with `--check --diff`.
4. Roll changes with `serial: 1`: replicas first, wait until `patronictl list` shows streaming with zero lag before moving on, switchover before touching the primary, and never restart the primary directly. Use `patronictl restart` for parameters that need a restart.
5. Pull secrets from Vault and use `no_log: true`.
6. Pin package versions (PostgreSQL, Patroni, etcd, HAProxy, PgBouncer) from an internal mirror and upgrade deliberately.
7. Test with ansible-lint, yamllint and Molecule with testinfra on lab VMs, including a sizing test that feeds three hardware profiles (4 cores and 8 GB, 16 cores and 64 GB, 64 cores and 512 GB) through the sizing variables and asserts the rendered values; run them in CI, and if possible run a nightly chaos job in the lab.
8. Repo hygiene: code review, tagged releases, changelog, a license file, and a README linking architecture and runbooks.

## 12. Operations, pilot and go-live (weeks 13-14)

**Runbooks to write and rehearse:** planned switchover; unplanned failover recovery; reinitialize a replica; add or replace a DB node; replace an etcd member; certificate rotation; point-in-time restore; DR promotion and failback; WAL volume full; connection exhaustion; transaction ID wraparound warning; HAProxy or keepalived failure; re-sizing after a CPU or RAM change. Link every alert to its runbook.

**Upgrades:** minor versions roll replicas first, then a switchover, then the old primary. For major versions, rehearse in the lab and use either `pg_upgrade` (following Patroni's documented procedure) or logical replication to a new cluster for near-zero downtime.

**Pilot:** mirror or shadow traffic first, then move a non-critical workload, then ramp 5%, 25%, 100% with rollback criteria written beforehand. Hold at each step long enough to see a full business cycle, including daily peak and batch windows.

**Capacity:** review monthly (disk growth, connections, lag trend, p99) and plan expansion at 60-70% utilization.

**Go/no-go checklist** (every item must be yes):

- Load tests meet the Phase 0 requirements (TPS and p99) with headroom.
- The chaos matrix passed on production-class hardware.
- RPO and RTO are measured, not assumed.
- Restore and DR drills passed within the last 30 days.
- No `trust` rules, plaintext secrets or untested TLS paths remain.
- Monitoring and paging were verified end to end.
- Runbooks were rehearsed by someone other than their author.
- Ownership is clear: named on-call, plus a vendor support contract for PostgreSQL and the HA stack if your policy requires one.

## 13. Timeline, and when to choose something else

| Weeks | Phase |
| --- | --- |
| 1-2 | 0. Requirements and baseline |
| 3 | 1. Dedicated, secured etcd |
| 3-4 | 2. Patroni tuning, sync replication, failsafe |
| 5-6 | 3. HAProxy + PgBouncer replace pgpool-II |
| 6-7 | 4. PostgreSQL and OS tuning |
| 7-8 | 5. Security hardening |
| 8-9 | 6. Backup and DR |
| 9 | 7. Observability and canary writer |
| 10-12 | 8. Test campaign |
| 13-14 | Pilot and go-live |

Phases overlap and automation work spans all of them. Expect about 14 weeks for one engineer, and roughly 9-10 weeks for two.

When to choose something else:

- If you need failover under about 10 seconds or active-active across sites, PostgreSQL with Patroni is the wrong shape. Look at distributed SQL (CockroachDB, YugabyteDB, with different latency and compatibility trade-offs), or an in-memory replicated store for the hot path with PostgreSQL behind it.
- If writes exceed what one primary can do, shard (Citus or application-level partitioning) or split workloads onto separate clusters, for example charging, CDR ingestion and reporting.
- If you lack the people to run this, use a vendor-supported distribution or managed service (EDB, Percona, Crunchy, or your cloud's offering). On Kubernetes, consider CloudNativePG or Crunchy PGO.

Whatever you choose, keep the Phase 0 numbers. They decide whether the result is good enough.
