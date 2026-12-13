# Quick Start

> **Scope:** The one guide for the automated (Ansible) path, from zero to a running cluster. For topology and sizing read [Server Planning](../deployment/server-planning.md); to do the same by hand read the [Manual Deployment](../deployment/manual.md).

---

## 1. Prerequisites

- **4 VMs**: CentOS Stream 9 / RHEL 9, Debian 12, or Ubuntu. Three become DB nodes (`pg_nodes`), one is the backup node (`pg_backrest`). They need root SSH access (a sudo user is untested) and outbound internet access to the Percona, PGDG and EPEL repositories.
- **A control machine** with **ansible-core 2.16 or newer** and the one extra collection this repo uses:
  ```bash
  pip install ansible-core            # or your distro's ansible-core package
  ansible-galaxy collection install -r collections/requirements.yml   # ansible.posix
  ```
- **Network:** the nodes reach each other on 2379, 2380, 5432, 8008, 9000, 9694, 9898 and 9999 (see [Architecture](../concepts/architecture.md) for what each is for). The VIP must be unused and on the same subnet. Check the NIC name with `ip link`; the playbook auto-detects it, and `vip_interface_override` forces one.
- **Clocks:** NTP must be synchronised on every node. The autotune step refuses to continue otherwise.

## 2. Clone and set the inventory

```bash
git clone <repository-url> patroni-pgpool-ansible
cd patroni-pgpool-ansible
cp hosts.ini.example hosts       # edit the IPs
ssh-copy-id root@<each node>     # your SSH key must be authorised everywhere
```

The inventory has the `pg_nodes` group (3 hosts) and the `pg_backrest` group (1 host). An optional `etcd_nodes` group puts etcd on separate hosts (see [Resilience](../concepts/resilience.md)).

## 3. Set the variables

All secrets live in a separate, git-ignored `variables.yaml`:

```bash
cp variables.yaml.example variables.yaml    # fill in real passwords
ansible-vault encrypt variables.yaml        # recommended; edit later with: ansible-vault edit variables.yaml
```

The values you must change:

| Variable | Description |
|----------|-------------|
| `postgres_password`, `replicator_password`, `patroni_admin_password`, `percona_password`, `pgpool_password`, `pgpool_admin_password` | Strong random passwords. Playbook 00 refuses to run while any still contains `CHANGE_ME` |
| `pcp_password` | pgpool PCP admin. Strong, never reused (it is stored as an MD5 hash; see [Authentication](../concepts/authentication.md)) |
| `vip_address` | The floating virtual IP applications connect to |
| `patroni_scope` | Cluster name |
| `pg_version` | PostgreSQL major version (16 by default; the calculator accepts 14 to 19) |

You do **not** set memory, connection, pgpool or Patroni timing values. Playbook 00 measures the nodes and derives them. The only optional inputs are `autotune_pool_pairs` and `autotune_overrides` in `group_vars/all/sizing_inputs.yml`. Never commit `variables.yaml`; see [Security](../operations/security.md).

## 4. Deploy

```bash
ansible-playbook -i hosts site.yml --syntax-check
ansible-playbook -i hosts site.yml --ask-vault-pass      # ~10-15 minutes on a fast mirror, 25+ when the Percona mirror is slow; drop the flag if not encrypted
```

To look at the derived values before anything is installed, run `ansible-playbook -i hosts playbooks/00_Autotune.yml` first and read `.autotune/derived.json` (or the summary it prints).

What you will see: play 00 measures the nodes and derives the configuration; 01 installs packages (slowest); 02 forms the etcd quorum; 03 bootstraps PostgreSQL and Patroni (primary first); 04 starts the pgpool watchdog cluster and the VIP; 05 wires pgBackRest and its verification timers; 06 deploys self-healing, health monitoring and the drift check; 08 is a read-only sizing and authentication check. PMM (play 07) is disabled by policy and commented out in `site.yml`.

## 5. Post-deployment checklist

1. **Patroni is green:** `patronictl -c /etc/patroni/patroni.yml list` shows one `Leader` and two `Streaming` replicas with `0` lag.
2. **etcd is healthy:** `ETCDCTL_API=3 etcdctl --endpoints=http://<node-ip>:2379 endpoint health` (use `https` and the client certificates when `etcd_tls` is on).
3. **pgpool owns the VIP:** `pcp_watchdog_info -h localhost -p 9898 -U <pcp_user> -w`, then `ip addr show <nic> | grep <vip>`.
4. **You can connect through the VIP:** `psql -h <vip> -p 9999 -U postgres -d postgres -c "SELECT 1;"`, and `-c 'show pool_nodes'` should list three backends, all `up`, one `primary` and two `standby`. pgpool needs up to a minute after play 04 before the VIP is up. A role that is not `postgres` must be in `pgpool_app_users` first (see [Authentication](../concepts/authentication.md)).
5. **pgBackRest has a stanza and a first backup** (play 05 creates both): `sudo -iu postgres pgbackrest --stanza=<patroni_scope> info`
6. **The read-only checks are clean:** the output of play 08 lists any configuration drift, non-SCRAM roles and expiring certificates. The timers it relies on are `pg-config-drift.timer`, `pgbackrest-restore-test.timer` and the health timers.

## Rerunning safely

Every playbook can be re-run. The destructive purge sections run only with `fresh_install: true`, and etcd state is wiped only with `etcd_force_reset: true` (fresh bootstrap or disaster recovery). If something fails midway, fix it and re-run `site.yml`. Playbook 03 is the exception: it refuses to run over an existing cluster unless `fresh_install: true`. After you re-bootstrap the database, play 05 stops with `do not match the database` because the pgBackRest repository still holds the old stanza; run `sudo -iu postgres pgbackrest --stanza=<patroni_scope> stanza-upgrade` on the backup node once and re-run 05. On a running cluster a changed setting goes in with `patronictl edit-config`, and settings that need a restart are applied one node at a time, replicas first (see [Runbooks](../operations/runbooks.md), section 4); re-running 00 and the affected playbook is for a new cluster.

---

## Further Reading

- [Server Planning](../deployment/server-planning.md) — topology and sizing
- [Repository Contents](../deployment/repository-contents.md) — playbook sequence and defaults
- [Operations](../operations/operations.md) — daily commands after deployment
- [Runbooks](../operations/runbooks.md) — maintenance, rebuilds, restores, rotations
