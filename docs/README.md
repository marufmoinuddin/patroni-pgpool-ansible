# Documentation Index

Reference documentation for the Patroni + PostgreSQL + pgpool-II HA cluster.
Start with the [Quick Start](getting-started/quick-start.md).

## Getting started

| Document | Contents |
|----------|----------|
| [Quick Start](getting-started/quick-start.md) | The Ansible path: prerequisites, inventory, variables, deploy, post-deploy checklist |
| [Server Planning](deployment/server-planning.md) | Hardware/VM sizing and network layout |

## Concepts

| Document | Contents |
|----------|----------|
| [Architecture](concepts/architecture.md) | Component overview and data/access plane split |
| [HA Fundamentals](concepts/ha-fundamentals.md) | Quorum, leader lock, fencing, RPO/RTO |
| [Patroni Internals](concepts/patroni-internals.md) | Leader election, DCS keys, failover mechanics |
| [pgpool-II](concepts/pgpool.md) | Pooling, routing, watchdog, VIP |
| [Resilience](concepts/resilience.md) | Self-healing, watchdog hardening, rejoin behavior |
| [Choosing a Design](concepts/choosing-a-design.md) | This repo (Patroni, automatic failover) versus the Pgpool-with-a-human sibling: measured comparison and decision criteria |
| [Lab evidence](evidence/) | The measured results behind the numbers in these docs (two labs, two designs). Read them as three different claims: a failover that worked, 0 acknowledged commits lost in a particular run, and a durability guarantee under a defined failure model; the labs show the first two |
| [Validation status](evidence/validation-status.md) | Versions, dates and scenarios each lab run covered, what "0 lost" means, and the re-validation checklist for version changes |
| [Authentication](concepts/authentication.md) | Which path uses which method; the one MD5 use |

## Deployment

| Document | Contents |
|----------|----------|
| [Manual (by hand)](deployment/manual.md) | The same steps as shell commands, including Step 0 (the calculator by hand) |
| [Repository Contents](deployment/repository-contents.md) | What every file in the repo is for |

## Operations

| Document | Contents |
|----------|----------|
| [Daily Commands](operations/operations.md) | Switchover, reinit, status, backups |
| [Runbooks](operations/runbooks.md) | Routine checks, maintenance, rolling restart, node and etcd rebuild, restore and point-in-time recovery, password and certificate rotation; each marked tested or not |
| [Security](operations/security.md) | Secrets, exposure, firewall |

## Troubleshooting

| Document | Contents |
|----------|----------|
| [Common Issues](troubleshooting/troubleshooting.md) | Symptoms → causes → fixes |

## Limitations

| Document | Contents |
|----------|----------|
| [Limitations](limitations.md) | What is not implemented, behaviour to plan around, what has not been run on a cluster, how far the numbers carry |

## Upstream documentation

[Patroni](https://patroni.readthedocs.io/) · [Percona Distribution for PostgreSQL](https://docs.percona.com/postgresql/) · [pgpool-II](https://www.pgpool.net/docs/) · [pgBackRest](https://pgbackrest.org/) · [etcd](https://etcd.io/docs/) · [PMM](https://www.percona.com/software/database-tools/percona-monitoring-and-management)
