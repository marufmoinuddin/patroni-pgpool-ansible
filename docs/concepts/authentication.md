# Authentication: what uses which method

The stack uses SCRAM-SHA-256 for every database login. One MD5 use remains, and it cannot be removed.

| Path | Method | Where it is set |
|------|--------|-----------------|
| Client or application to PostgreSQL | `scram-sha-256` (`hostssl` when `pg_ssl` is on) | `pg_hba` in `playbooks/03_Configure_Patroni.yml` |
| Replication, local replicator | `scram-sha-256` | same |
| Local socket | `peer` (OS user must match the database user) | same |
| Client to pgpool | `scram-sha-256`, including the local socket; subnets from `pg_hba_subnets` plus `pgpool_client_subnets` | `pool_hba.conf` in `playbooks/04_Configure_Pgpool.yml` |
| pgpool to PostgreSQL (backend and health checks) | SCRAM, using the password in `pool_passwd` | same |
| Stored password hashes | SCRAM verifiers (`password_encryption: scram-sha-256`, set explicitly) | Patroni parameters |
| **pgpool PCP admin (`pcp.conf`)** | **MD5 hash. pgpool-II 4.7 accepts only this format** | `playbooks/04_Configure_Pgpool.yml` |

## The one MD5 use

`pcp.conf` holds an MD5 hash of the PCP admin password, because that is the only format pgpool-II 4.7 documents for the file. It guards only the `pcp_*` control channel, not database access. Use a long random `pcp_password` that is not reused, and firewall port 9898 to the DB nodes. PCP has no access list, and the switchover signal script calls PCP on the other pgpool nodes, so the listener has to stay reachable between them.

The PCP user is no longer a PostgreSQL role. Older deployments may still have the role; drop it if nothing else uses it.

## pgpool passwords

pgpool needs the real passwords to complete the SCRAM exchange, so `pool_passwd` and the `health_check_password` and `sr_check_password` lines hold them, readable by the postgres user only. With `pgpool_encrypt_passwords: true` they are AES-256 encrypted with `pg_enc` instead, using one key shared by all pgpool nodes. That option is off by default because it has not been run on a cluster.

## Application users

pgpool authenticates every client itself, so a role that exists in PostgreSQL but not in `pool_passwd` is refused through the VIP with `pool_passwd file does not contain an entry for "<role>"` (found in the first lab run). List the application roles in `pgpool_app_users` (`name` and `password`) in `variables.yaml` and re-run play 04. The role still has to be created in PostgreSQL with the same password.

## Checking a running cluster

`playbooks/08_Apply_Sizing.yml` lists every login role whose password is not a SCRAM verifier. Roles created before `password_encryption` was `scram-sha-256` keep an MD5 hash until their password is set again.
