# Security Notes — Change These Before Production

> ⚠️ **All secrets are now managed in `variables.yaml` (not in playbooks).** The repository ships with `variables.yaml.example` containing placeholder values. **Copy it to `variables.yaml`, fill in your real passwords, and encrypt with `ansible-vault` before production use:**

| Variable in `variables.yaml` | Purpose | Production Value |
|-------------------------------|---------|------------------|
| `postgres_password` | PostgreSQL superuser | **Strong random** |
| `replicator_password` | Streaming replication user | **Strong random** |
| `patroni_admin_password` | Patroni REST API admin | **Strong random** |
| `percona_password` | Percona monitoring user | **Strong random** |
| `pgpool_password` | pgpool health-check role (`pg_monitor`) | **Strong random** |
| `pgpool_app_users` | Application roles that log in through the VIP; their passwords are stored in `pool_passwd` (plain, or AES with `pgpool_encrypt_passwords`) | **Strong random per application**; create the same role in PostgreSQL |
| `pcp_password` | Pgpool PCP admin (stored as an MD5 hash, the only format pgpool 4.7 accepts; see [Authentication](../concepts/authentication.md)) | **Strong random, never reused** |
| `pmm_admin_password` | PMM web UI admin | **Strong random** |
| `pg_pmm_user_password` | PMM PostgreSQL monitor user | **Strong random** |
| SSH (pgBackRest) | auto-generated keys | Already unique per deployment — store securely |

**Best practices:**

- Use **Ansible Vault** for the entire `variables.yaml`: `ansible-vault encrypt variables.yaml` — then run playbooks with `--ask-vault-pass`
- **Never commit `variables.yaml` to git** — it's in `.gitignore`. Only `variables.yaml.example` is committed.
- Restrict firewall rules to the **cluster subnet** only
- Never expose etcd (:2379/2380), Patroni REST (:8008), or PostgreSQL (:5432) to the public internet — only the pgpool VIP (:9999) should be reachable by application/admin networks (and PMM :443, where enabled — it is disabled by policy in `site.yml`)
- Put the `pgpass` file somewhere private with `0600` permissions (the playbook uses `/tmp/pgpass0` for bootstrap simplicity — move it after first boot if you prefer)
- Keep PMM behind a VPN or at minimum behind strong auth (change the admin password on first login) — relevant only if you re-enable PMM (play 07)

---

## Further Reading

- [Authentication](../concepts/authentication.md) — which path uses which method
- [Resilience](../concepts/resilience.md) — fencing, witness etcd, self-healing
- [Server Planning](../deployment/server-planning.md) — firewall/network topology