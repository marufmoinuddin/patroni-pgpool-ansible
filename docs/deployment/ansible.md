# Deployment Method A — Ansible (Automated)

> **Scope:** The recommended deployment path. One command deploys the whole cluster, and every playbook is **idempotent** — you can re-run it safely.

---

## Step 1 — Prerequisites

- **4 CentOS Stream 9 (or RHEL 9) VMs** with:
  - root SSH access (or a sudo user)
  - Outbound internet access (to reach Percona / EPEL / Docker repos)
- **Ansible 2.16+** installed on the machine you run from (your laptop or the VPS):
  ```bash
  # On CentOS/RHEL
  sudo dnf install -y ansible-core
  # On Ubuntu/Debian
  sudo apt install -y ansible
  # Or via pip in a venv
  python3 -m venv ~/ansible-venv && source ~/ansible-venv/bin/activate
  pip install ansible
  ```
- **Network connectivity** between all nodes (ports 2379, 2380, 5432, 8008, 9000, 9898, 9999)
- **VIP `192.168.122.200`** must be unused and routable on the same subnet
- The correct NIC name on your VMs (this repo uses `eth0`; check with `ip link`)

See [Server Planning](server-planning.md) for topology and sizing.

## Step 2 — Clone and Edit the Inventory

```bash
git clone https://github.com/marufmoinuddin/patroni-pgpool-ansible.git
cd patroni-pgpool-ansible
cp hosts.ini.example hosts.ini
vim hosts.ini
```

The inventory looks like this:

```ini
[pg_nodes]
percona-node-1 ansible_host=192.168.122.150 ansible_user=root
percona-node-2 ansible_host=192.168.122.151 ansible_user=root
percona-node-3 ansible_host=192.168.122.152 ansible_user=root

[pg_backrest]
percona-pgbackrest ansible_host=192.168.122.153 ansible_user=root
```

Replace the IPs with your own. The `ansible_user=root` means Ansible connects as root directly — make sure your SSH key is authorized on every node:

```bash
ssh-copy-id root@192.168.122.150
ssh-copy-id root@192.168.122.151
ssh-copy-id root@192.168.122.152
ssh-copy-id root@192.168.122.153
```

## Step 3 — Adjust Variables (Important!)

All secrets are now managed in a separate **`variables.yaml`** file (not committed to git). This allows you to encrypt it with `ansible-vault` and keep passwords out of playbooks.

**Quick start:**
```bash
# 1. Copy the example and edit with your real values
cp variables.yaml.example variables.yaml
vim variables.yaml

# 2. (Recommended) Encrypt it with ansible-vault
ansible-vault encrypt variables.yaml

# 3. Edit later with: ansible-vault edit variables.yaml
```

**These are the values you most likely need to change in `variables.yaml`:**

| Variable | Description | Example |
|----------|-------------|---------|
| `patroni_scope` | Cluster name | `maruf` |
| `postgres_password` | PostgreSQL superuser password | **strong random** |
| `replicator_password` | Replication user password | **strong random** |
| `patroni_admin_password` | Patroni REST API admin | **strong random** |
| `percona_password` | Percona monitoring user | **strong random** |
| `pgbouncer_auth_password` | PgBouncer `auth_query` user | **strong random** |
| `pmm_admin_password` | PMM web UI admin | **strong random** |
| `pg_pmm_user_password` | PMM PostgreSQL monitor user | **strong random** |
| `haproxy_vip_address` | Floating Virtual IP (HAProxy + keepalived) | `192.168.122.201` |
| `vip_interface_override` | NIC for the VIP (omit to auto-detect) | `eth0` |

> ⚠️ **Never commit `variables.yaml` to git** — it's in `.gitignore`. Only commit `variables.yaml.example`. Full details in [Security](../operations/security.md).

## Step 4 — Run the Deployment

```bash
# Check the whole suite parses correctly
ansible-playbook -i hosts site.yml --syntax-check

# Run everything (this takes ~10-15 minutes)
# If you encrypted variables.yaml with ansible-vault:
ansible-playbook -i hosts site.yml --ask-vault-pass

# If you did NOT encrypt (not recommended for production):
ansible-playbook -i hosts site.yml
```

> ⏳ What you'll see: play 01 installs packages on all nodes (slowest), play 02 forms the etcd quorum, play 03 bootstraps PostgreSQL with Patroni (primary first, then replicas), play 05 wires up pgBackRest, play 08 applies hardware-derived sizing, play 10 brings up the HAProxy + PgBouncer access layer, and play 06 deploys the cluster self-heal + health monitoring **last** (it checks the access layer, so it must not start before it exists). **Green = done.** (PMM, play 07, is **disabled by policy** — commented out in `site.yml`.)

## Step 5 — Post-Deployment Checklist

1. **Patroni cluster is green:**
   ```bash
   patronictl -c /etc/patroni/patroni.yml list
   ```
   You should see one `Leader` and two `Streaming` replicas with `0` lag.

2. **etcd quorum is healthy:**
   ```bash
   ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 endpoint health
   ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 member list
   ```

3. **The access layer owns the VIP:**
   ```bash
   systemctl is-active haproxy keepalived pgbouncer@txn-1 pgbouncer@sess-1
   ss -lnt | grep -E ':(5000|5001|5002|6432|6433) '
   ip addr show eth0 | grep 192.168.122.200
   ```

4. **You can connect through the VIP:**
   ```bash
   psql -h 192.168.122.200 -p 9999 -U postgres -d postgres -c "SELECT 1;"
   ```

5. **pgBackRest stanza + first backup** — play 05 runs `stanza-create` and an initial `--type=full backup` automatically. Verify them (and schedule ongoing backups):
   ```bash
   sudo -iu postgres pgbackrest --stanza=maruf info
   ```

6. **PMM (optional)** — PMM is **disabled by policy** in `site.yml` (play 07 is commented out). If you re-enable it, the PMM web UI is at `https://192.168.122.153:443` (user `admin` / your chosen password) and you should see 3 PostgreSQL nodes reporting metrics.

## Rerunning Safely

Every playbook is idempotent. If something failed midway, fix it and re-run:

```bash
ansible-playbook -i hosts site.yml
```

Play 02 never wipes etcd data on re-runs — the destructive wipe happens **only when `etcd_force_reset: true`** (fresh bootstrap / DR restore). If your cluster is already healthy and you re-run, Patroni will simply reconnect — **your data is safe** (see [Resilience](../concepts/resilience.md)).

---

## Further Reading

- [Repository Contents](repository-contents.md) — full playbook sequence and defaults
- [Manual Deployment](manual.md) — the same steps by hand (no Ansible)
- [Operations Guide](../operations/operations.md) — daily commands after deployment
- [Security](../operations/security.md) — change these before production