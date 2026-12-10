# Quick Start

> **Scope:** The fastest path from zero to a running cluster with Ansible. For the full prerequisite detail, topology, and sizing read [Server Planning](../deployment/server-planning.md).

---

## 1. Clone the Repository

```bash
git clone https://github.com/marufmoinuddin/patroni-pgpool-ansible.git
cd patroni-pgpool-ansible
```

## 2. Configure the Inventory

```bash
cp hosts.ini.example hosts.ini
vim hosts.ini
```

The inventory has 4 hosts: 3 PostgreSQL/Patroni/etcd nodes (`pg_nodes`) and 1 backup node (`pg_backrest`). Replace the IPs with your own and make sure your SSH key is authorized on every node:

```bash
ssh-copy-id root@192.168.122.150
ssh-copy-id root@192.168.122.151
ssh-copy-id root@192.168.122.152
ssh-copy-id root@192.168.122.153
```

## 3. Adjust Variables (Important!)

All secrets live in a separate, git-ignored `variables.yaml` (not in playbooks). Copy the example, fill in real passwords, and encrypt it:

```bash
cp variables.yaml.example variables.yaml
vim variables.yaml

# (Recommended) Encrypt before production use
ansible-vault encrypt variables.yaml
```

> ⚠️ **Never commit `variables.yaml` to git.** Only `variables.yaml.example` is committed. See [Security](../operations/security.md).

## 4. Deploy

```bash
# Check the whole suite parses
ansible-playbook -i hosts site.yml --syntax-check

# Run everything (~10-15 minutes). If you encrypted variables.yaml:
ansible-playbook -i hosts site.yml --ask-vault-pass
```

> ⏳ Play 01 installs packages (slowest), play 02 forms the etcd quorum, play 03 bootstraps PostgreSQL + Patroni, play 05 wires pgBackRest, play 08 applies hardware-derived sizing, play 10 brings up the HAProxy + PgBouncer access layer, and play 06 deploys the cluster self-heal + health monitoring **last** (it checks the access layer, so it must not start before it exists). **Green = done.** (PMM, play 07, is **disabled by policy** — commented out in `site.yml`.)

## 5. Post-Deployment Checklist

1. **Patroni cluster is green:**
   ```bash
   patronictl -c /etc/patroni/patroni.yml list
   ```
   One `Leader`, two `Streaming` replicas, `0` lag.

2. **etcd quorum healthy:**
   ```bash
   ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 endpoint health
   ```

3. **The access layer is up and owns the VIP:**
   ```bash
   systemctl is-active haproxy keepalived pgbouncer@txn-1 pgbouncer@sess-1
   ss -lnt | grep -E ':(5000|5001|5002|6432|6433) '   # all five listen
   ip -4 addr show | grep 192.168.122.201              # exactly one node holds it
   ```

4. **Connect through the VIP:**
   ```bash
   psql -h 192.168.122.200 -p 9999 -U postgres -d postgres -c "SELECT 1;"
   ```

5. **pgBackRest stanza + first backup** — play 05 runs `stanza-create` and an initial `--type=full backup` automatically. Verify them (and schedule ongoing backups):
   ```bash
   sudo -iu postgres pgbackrest --stanza=maruf info
   ```

6. **PMM (optional)** — PMM is **disabled by policy** in `site.yml` (play 07 is commented out). If you re-enable it, the PMM web UI is at `https://192.168.122.153:443` (user `admin` / your password) — 3 PostgreSQL nodes reporting.

## Rerunning Safely

Every playbook is safe to re-run: the destructive purge/wipe sections only execute with `fresh_install: true`, and etcd state is only wiped with `etcd_force_reset: true` (fresh bootstrap / DR restore). If something failed midway, fix it and re-run `ansible-playbook -i hosts site.yml`.

---

## Further Reading

- [Ansible Deployment](../deployment/ansible.md) — step-by-step deployment detail
- [Server Planning](../deployment/server-planning.md) — topology and sizing
- [Repository Contents](../deployment/repository-contents.md) — playbook sequence and defaults
- [Validation](../operations/validation.md) — the fault-injection evidence behind this repo