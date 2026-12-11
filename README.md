# Patroni + PostgreSQL HA cluster with Ansible

Ansible playbooks that deploy a **3-node PostgreSQL 16 high-availability cluster** and keep it
running afterwards:

| Plane | Components |
|---|---|
| Data | PostgreSQL 16 (Percona Distribution), **Patroni** (leader election, failover), **etcd** (consensus), **pgBackRest** (backup, point-in-time recovery) |
| Access | **HAProxy** (one entry point, three ports), **PgBouncer** (connection pooling), **keepalived** (virtual IP) |

Targets Debian 12 / Ubuntu and RHEL / CentOS Stream 9. Clients connect to one virtual IP:

| Port | Goes to | Use for |
|---|---|---|
| `5000` | the current primary | writes |
| `5001` | all nodes | read-only queries |
| `5002` | the current primary, session pooling | sessions that need `SET`, advisory locks, ... |

Patroni decides who is primary; HAProxy asks each node's Patroni REST API every second and routes
accordingly. The virtual IP follows HAProxy's health, not database leadership, so a database failover
does not disturb client routing. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full picture.

> **Status.** Built and exercised on a 3-node Debian 12 lab (VMs): failover under a canary writer
> (50 hard-crash failovers, 0 lost acknowledged commits, max client-visible write gap 0.41 s) and each
> day-2 playbook once. **Not verified:** RHEL, production workloads, dedicated etcd hosts, PostgreSQL 18.
> Rehearse on your own staging cluster first.

## Quick start

You need a control machine with Python 3 and SSH root access to four hosts: three database nodes and
one backup host. Hostnames resolve between the nodes, clocks are synchronised, and the firewall allows
the ports above plus `2379/2380` (etcd), `5432`, `8008` (Patroni) and VRRP.

```bash
git clone https://github.com/marufmoinuddin/patroni-pgpool-ansible.git
cd patroni-pgpool-ansible

pip install ansible-core
ansible-galaxy collection install -r requirements.yml

cp hosts.ini.example hosts               # set the real IPs (groups: pg_nodes, pg_backrest)
cp variables.yaml.example variables.yaml # replace every CHANGE_ME_* value; set haproxy_vip_address
ansible-vault encrypt variables.yaml     # recommended; then add --ask-vault-pass below

ansible-playbook -i hosts site.yml       # roughly 10-15 minutes
```

Verify:

```bash
patronictl -c /etc/patroni/patroni.yml list              # one Leader, two streaming replicas
psql -h <VIP> -p 5000 -U postgres -c 'select pg_is_in_recovery()'   # f  (primary)
psql -h <VIP> -p 5001 -U postgres -c 'select pg_is_in_recovery()'   # t or f (any node)
```

`variables.yaml` (never committed) holds every secret and tunable; `variables.yaml.example` documents
each one. Sizing (shared buffers, connections, pool sizes, kernel settings) is **computed** from each
node's CPU and RAM; the knobs you can change are in `group_vars/all/sizing_inputs.yml`. On very small
VMs the sizing refuses to run: set `sz_cores_override` / `sz_ram_mb_override`.

## What `site.yml` runs

In this order (the order matters; the health monitor must come last):

| # | Playbook | Does |
|---|---|---|
| 01 | `01_Install_Percona.yml` | repositories, PostgreSQL, Patroni, packages |
| 02 | `02_Configure_Etcd.yml` | etcd cluster and quorum check |
| 03 | `03_Configure_Patroni.yml` | PostgreSQL + Patroni bootstrap |
| 04 | `04_Configure_Pgbackrest.yml` | pgBackRest repository, stanza, backup timers |
| 07 | `07_Apply_Sizing.yml` | computed PostgreSQL / kernel tuning, pushed to the Patroni DCS |
| 09 | `09_Deploy_HAProxy_PgBouncer.yml` | HAProxy, PgBouncer fleet, keepalived VIP |
| 05 | `05_Configure_Cluster_Health.yml` | self-heal timer and health monitor |

Optional, outside `site.yml`: `06` PMM monitoring (disabled by default) and `08_Generate_TLS.yml`
(TLS for etcd and the Patroni API; run `01`, then `08`, then `site.yml`, with `https://` etcd endpoints).

**`03_Configure_Patroni.yml` is a bootstrap playbook.** It refuses to run over an existing cluster, so
editing it never changes a running cluster. Use the day-2 playbooks below.

## Day-2 operations

These change a **running** cluster. Run them from the control node, never from a database node. Each
one refuses to start unless the cluster is healthy (one leader, every member streaming within a lag
budget, a synchronous standby, etcd quorum) and works one node at a time, replicas first and the
leader last via a planned switchover.

| Playbook | Purpose |
|---|---|
| `10_Converge_Patroni.yml` | apply `variables.yaml` changes to a live cluster (`--check --diff` shows the drift first) |
| `11_Rolling_Minor_Update.yml` | rolling PostgreSQL / Patroni / pgBackRest minor update |
| `12_Reinit_Replica.yml` | rebuild one replica from the primary |
| `13_Restore_PITR.yml` | **destructive**: whole-cluster point-in-time restore from pgBackRest |
| `14_Replace_DB_Node.yml` | replace a failed database node (same name and IP) |
| `15_Replace_Etcd_Member.yml` | replace one etcd member |
| `16_Rotate_Certificates.yml` | check expiry / rotate the internal leaf certificates, no restart |
| `17_Upgrade_Major.yml` | major upgrade with `pg_upgrade --link` (pre-checks only unless confirmed) |
| `18_Rollback_Major.yml` | roll back an upgrade while the new server has not started |

Usage and flags are in each playbook's header comment. Every one ran once on the lab above; treat that
as "it works there", not as a guarantee for your hardware.

## Without Ansible

[docs/deployment/manual.md](docs/deployment/manual.md) builds the same cluster, and runs the day-2
procedures, with plain shell commands. Its config blocks were diffed against what the real templates
render, and a by-hand run on the Debian 12 lab built a working cluster and exercised most of the
day-2 procedures. TLS, PMM, RHEL and PostgreSQL 18 were not run by hand; the document states exactly
what has and has not been run.

## CI

GitHub Actions syntax-checks every playbook, runs `yamllint`, and runs `ansible-lint` as an advisory
check. Before a change reaches a real cluster, run `ansible-playbook --syntax-check` and, for day-2
playbooks, `--check --diff` against a staging cluster.

## Contributing

[AGENTS.md](AGENTS.md) holds the conventions, the definition of done and the gotchas (it is written for
AI coding agents but is the contributor guide too).

## License

MIT. See [LICENSE](LICENSE).
