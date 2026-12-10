# Documentation Index

Reference documentation for the Patroni + PostgreSQL + HAProxy + PgBouncer HA cluster.
Start with the [Quick Start](getting-started/quick-start.md).
The pgpool-era guides were removed with roadmap R3 — they documented a stack
this repository no longer deploys.

## For AI agents / new contributors

| Document | Contents |
|----------|----------|
| [AGENTS.md](../AGENTS.md) | **Start here** — commands, conventions, boundaries, gotchas |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Compact architecture: Mermaid diagram, module responsibilities, decisions |
| [DOMAIN.md](DOMAIN.md) | Glossary: Patroni, DCS, quorum commit, RPO/RTO, pool modes, R-phases |
| [decisions/](decisions/) | ADRs: access layer choice, quorum commit |

## Getting started

| Document | Contents |
|----------|----------|
| [Quick Start](getting-started/quick-start.md) | Prerequisites, inventory, variables, first deploy, post-deploy checklist |
| [Server Planning](deployment/server-planning.md) | Hardware/VM sizing and network layout |

## Concepts

| Document | Contents |
|----------|----------|
| [Architecture](concepts/architecture.md) | Component overview and data/access plane split |
| [HA Fundamentals](concepts/ha-fundamentals.md) | Quorum, leader lock, fencing, RPO/RTO |
| [Patroni Internals](concepts/patroni-internals.md) | Leader election, DCS keys, failover mechanics |
| [Resilience](concepts/resilience.md) | Self-healing, watchdog hardening, rejoin behavior |

## Deployment

| Document | Contents |
|----------|----------|
| [Ansible (automated)](deployment/ansible.md) | Playbook-by-playbook walkthrough |
| [Manual (by hand)](deployment/manual.md) | The same steps as shell commands |
| [Repository Contents](deployment/repository-contents.md) | What every file in the repo is for |

## Operations

| Document | Contents |
|----------|----------|
| [Daily Commands](operations/operations.md) | Switchover, reinit, status, backups |
| [Validation](operations/validation.md) | How the design was verified |
| [Security](operations/security.md) | Secrets, TLS, pg_hba |
| [Production Recommendations](operations/production-recommendations.md) | Hardening checklist for real deployments |
| [R1 Access-Layer Validation](operations/r1-access-layer-validation.md) | Execution runbook for the roadmap R1 gates (campaign, read distribution, chaos tests) |
| [R2 Cutover](operations/r2-cutover.md) | Shadow traffic, per-app cutover, and the rollback options that remain after pgpool was removed |

## Solutions & decision guides

| Document | When to read it |
|----------|-----------------|
| [Patroni + pgpool-II vs HAProxy + PgBouncer](solutions/patroni-pgpool-vs-haproxy-pgbouncer.md) | Choosing the access layer |
| [Preferred Primary Node](solutions/preferred-primary-node.md) | Pinning the primary with failover_priority |
| [Patroni Promotion Mechanism](solutions/patroni-promotion-mechanism.md) | Deep dive on failover internals |
| [Failover Test Report](solutions/failover-test-report.md) | Recorded fault-injection evidence |

## Troubleshooting

| Document | Contents |
|----------|----------|
| [Common Issues](troubleshooting/troubleshooting.md) | Symptoms → causes → fixes |
| [Failure Testing](troubleshooting/failover-testing.md) | How to run your own fault injection |

## Planning & audits

| Document | Contents |
|----------|----------|
| [Architecture Roadmap](architecture-roadmap.md) | The next-generation plan: access-layer decision (PgDog vs HAProxy+PgBouncer vs pgpool), target architecture, migration gates |
| [Telco-Grade Improvement Plan](telco-grade-improvement-plan.md) | The phased roadmap this repo implements |
| [Production Audit (2026-12-09)](audits/patroni-pgpool-ansible-audit-2026-12-09.md) | Read-only audit: findings, scorecard, remediation plan |

## References

| Document | Contents |
|----------|----------|
| [External References](reference/external-references.md) | Upstream docs for every component |
