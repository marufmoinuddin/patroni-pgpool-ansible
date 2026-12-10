# AGENTS.md

## Project overview
Ansible playbooks that deploy a production-grade **3-node PostgreSQL 16 HA cluster**:
Patroni + etcd for the data plane, **HAProxy + PgBouncer + keepalived** for the access
plane, pgBackRest for backup/PITR. Targets Debian/Ubuntu and RHEL/CentOS Stream 9.
Consumers are DBAs/ops engineers running telco-grade clusters. **pgpool-II is NOT part
of the stack** — removed in roadmap "R3", and CI enforces it stays gone.

## Quick start
Prerequisites: `python3` + `pip`, network access to target hosts, SSH root keys
(`ansible.cfg` uses `become=true` / `user=root`). No package.json/lockfile — this is a
pure Ansible repo; the "package manager" is `pip` + `ansible-galaxy`. CI installs the
latest `ansible-core`; verified locally with **ansible-core 2.22.1 / Python 3.14.10**.
`TODO: minimum supported ansible-core / Python version is not pinned anywhere in the
repo or CI — only "latest" is tested.`

```bash
pip install ansible-core
ansible-galaxy collection install -r requirements.yml   # ansible.posix (playbook 05)
cp variables.yaml.example variables.yaml                # then edit ALL CHANGE_ME_* values
cp hosts.ini.example hosts                              # then set real IPs
ansible-playbook -i hosts site.yml                      # full deploy
```

`site.yml` deploys 13 plays in a **fixed order** (see Gotchas — order matters).

## Commands
CI (`.github/workflows/ci.yml`) is the source of truth; every row below was run.

| Task | Command |
|------|---------|
| Install deps | `pip install ansible-core && ansible-galaxy collection install -r requirements.yml` |
| Env setup | `cp variables.yaml.example variables.yaml && cp hosts.ini.example hosts` |
| Deploy everything | `ansible-playbook -i hosts site.yml` |
| Deploy one playbook | `ansible-playbook -i hosts playbooks/10_Deploy_HAProxy_PgBouncer.yml` |
| Syntax-check (all) | `for p in playbooks/*.yml site.yml; do ansible-playbook --syntax-check -i hosts.ini.example "$p"; done` |
| Test — sizing (no cluster) | `ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/sizing_selftest.yml` |
| Test — access-layer contract | `ansible-playbook -i tests/access_layer_test_inventory/hosts.yml tests/access_layer_selftest.yml` |
| Test — R3 invariants | `ansible-playbook -i tests/r3_invariants_inventory/hosts.yml tests/r3_decommission_selftest.yml` |
| Test — integration (Docker) | `ansible-playbook -i tests/integration/hosts.yml tests/integration/render-configs.yml && ./tests/integration/run.sh up` (teardown: `./tests/integration/run.sh down`) |
| Lint YAML | `yamllint -c .config/.yamllint .` |
| Lint shell | `shellcheck -S error $(find . -path ./.git -prune -o -name '*.sh' -print)` |
| Lint Ansible (advisory) | `ansible-lint --offline --config-file .config/ansible-lint.yml playbooks site.yml` |
| Format | *None configured.* No formatter exists in this repo. |
| Type-check | *N/A.* No type checker; no application code. |
| DB migrate / seed | *N/A.* No app schema/migrations. Only `pgbouncer.get_auth()` is created (playbook 10). |

Each suite is one playbook; use `--tags`/`--limit` where present, else run the whole
file (fast, no cluster needed).

## Project structure
```
site.yml                     # master playbook: imports playbooks/ in fixed order
ansible.cfg                  # inventory=hosts, become=true(root), roles_path=roles
hosts.ini.example            # inventory template (groups: pg_nodes, pg_backrest, [etcd_nodes] optional)
variables.yaml.example       # ALL tunables + secrets (copy -> variables.yaml, gitignored)
playbooks/                   # 9 playbooks: 01 install, 02 etcd, 03 Patroni, 05 pgBackRest,
                             # 06 health, 07 PMM(disabled), 08 sizing, 09 TLS, 10 access layer
                             # NB: there is no 04 — it was pgpool, deleted in R3
roles/pg_sizing/             # the only role: computes every tunable from CPU/RAM facts
group_vars/all/sizing.yml    # COMPUTED sizing formulas — DO NOT EDIT (see header)
group_vars/all/sizing_inputs.yml  # sizing INPUTS (workload knobs) — edit here
tests/                       # cluster-free suites + lab harness (tests/README.md)
tests/integration/           # container test: real configs -> HAProxy -> PgBouncer -> PG
docs/                        # narrative docs; index at docs/README.md
.config/                     # yamllint + ansible-lint configs
```
No monorepo/workspaces. `tests/results/` and `docs/audits/` are **committed evidence
records** — read them, rarely edit them. All shell logic lives **inline in playbooks**
(e.g. playbook 06 embeds `cluster_health.sh`); there is no `files/` directory.

## Architecture (brief)
Client → **VIP** (var `haproxy_vip_address`, default `.201`) → HAProxy (`:5000` writes / `:5001` reads / `:5002` session)
→ PgBouncer (`:6432` txn, `:6433` session) → PostgreSQL primary/replicas.
**Patroni + etcd** own leadership; HAProxy asks each node's Patroni REST API (`:8008`)
`GET /primary` every 1s (`inter 1s fall 2`). **keepalived floats the VIP on HAProxy
health, deliberately NOT on DB leadership.** Sizing is computed from hardware facts and
pushed to the Patroni DCS, so it survives reboots.

Full detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) ·
narrative: [docs/concepts/architecture.md](docs/concepts/architecture.md) ·
rationale: [docs/architecture-roadmap.md](docs/architecture-roadmap.md).

## Code conventions
- **FQCN modules only**: `ansible.builtin.copy`, `ansible.builtin.systemd` — never bare
  `copy:`. (Enforced as lint rule `fqcn`; the repo is clean.)
- **Task names**: sentence case, describe the outcome — `"Install PgBouncer"`,
  `"Fail if the PGDG keyring is missing or empty"`. Not `"install pgbouncer"`.
- **Handlers**: named `Restart <service>` (capital R), triggered by config changes;
  use `meta: flush_handlers` when a later task depends on the restart.
- **Distro branching**: `when: ansible_os_family == "Debian"` / `"RedHat"`. Never test
  `ansible_distribution`.
- **Comments explain WHY, not what** — non-obvious decisions cite the incident or
  measurement that motivated them, e.g. `"Found by the from-scratch site.yml run"`.
- **Secrets** live only in `variables.yaml` (gitignored, `0600`), referenced by name.
  A password is never embedded in a systemd unit or committed — read it at runtime.
- **Shell scripts**: `#!/bin/bash`, `set -euo pipefail`, banner header stating purpose
  + prerequisites + usage, fail **closed** (a gate must be able to fail).
- **Idempotency is required**: re-running a playbook must report `changed=0`. Use
  `creates:`, `changed_when`, `state:` — not `shell` for what a module can do.

## Testing
Tests live in `tests/` and are documented in [tests/README.md](tests/README.md).
- **Cluster-free (CI-blocking)**: `sizing_selftest.yml` (3 hardware profiles via fake
  inventory), `access_layer_selftest.yml` (asserts the real rendered config blocks),
  `r3_decommission_selftest.yml` (fails if pgpool returns).
- **Container**: `tests/integration/` runs the real configs through Docker Compose.
- **Needs a live cluster**: everything in `tests/scripts/` (canary, split-brain probe,
  failover campaigns). Never run these from a DB node.
- Naming: `*_selftest.yml` assertions, `*_test/<name>_inventory/hosts.yml` fixtures.
- **Mutation-test new assertions**: break the thing, confirm the test fails. A test
  that cannot fail is not evidence — this repo has been bitten by exactly that.

## Workflow & definition of done
Before calling a change done, all must pass (same as CI):
```bash
for p in playbooks/*.yml site.yml; do ansible-playbook --syntax-check -i hosts.ini.example "$p"; done
yamllint -c .config/.yamllint .
shellcheck -S error $(find . -path ./.git -prune -o -name '*.sh' -print)
ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/sizing_selftest.yml
ansible-playbook -i tests/access_layer_test_inventory/hosts.yml tests/access_layer_selftest.yml
ansible-playbook -i tests/r3_invariants_inventory/hosts.yml tests/r3_decommission_selftest.yml
```
- **Commits**: Conventional Commits with optional scope — `fix(10): ...`, `docs: ...`,
  `test(fsync): ...`, `feat!: ...` (breaking). Body explains the why and the evidence.
- **Branches**: `feature/<slug>`, `fix/<slug>`, `docs/<slug>`.
- **PRs**: no template or CODEOWNERS in repo. Describe the failure being fixed and the
  measurement/evidence that proves the fix — state what you ran, not just what you changed.
- `ansible-lint` is **advisory** (`continue-on-error`) with ~115 known findings
  (`ignore-errors`, `no-changed-when`, `run-once`). Don't "fix" them by claiming
  idempotency that isn't real; that needs a per-task review of its own.

## Boundaries
- ✅ **Always**: run the cluster-free suites before committing; keep FQCN; pass
  `when: ansible_os_family`; bump both `variables.yaml.example` and docs when a var changes.
- ⚠️ **Ask first**: adding a dependency/collection; changing `site.yml` play order;
  editing `group_vars/all/sizing.yml` formulas; touching `.github/workflows/ci.yml`;
  any change to the `:5000/:5001/:5002` + `:6432/:6433` port contract.
- 🚫 **Never**: commit `variables.yaml`, `hosts`, `tls/` or any key/password;
  re-run `playbooks/03_Configure_Patroni.yml` on a live cluster (destroys it — see
  Gotchas); re-introduce pgpool; edit `group_vars/all/sizing.yml` (override per-group)
  or `tests/results/**` evidence.

## Gotchas
- **Play order is load-bearing.** `08` (sizing) → `10` (access layer) → `06` (health
  monitor). The monitor checks access-layer units/ports, so running it earlier makes a
  fresh build report CRITICAL. CI asserts this order.
- **`03_Configure_Patroni.yml` intentionally REFUSES to re-run** if `patroni.yml` or a
  data dir exists (it would need `fresh_install: true`, which destroys the cluster).
  Consequence: **playbook edits never reach an existing cluster.** Fix live config
  surgically (backup → edit → validate YAML → `systemctl reload patroni`); day-2
  parameter changes go via the DCS (`patronictl edit-config`, or playbook `08`).
- **After any reboot**, verify the fleet: `/run` is tmpfs, so `pgbouncer@*` needs
  `RuntimeDirectory=pgbouncer/%i` to recreate `/run/pgbouncer` (already in the unit —
  it was a real bug). Check with `systemctl is-active pgbouncer@txn-1`.
- **`patronictl edit-config` uses `--apply FILE`, not `--apply-file`** (Patroni 4.x).
- **`05_Configure_Pgbackrest.yml` requires a `pg_backrest` host group** — the DB-node
  plays reference `groups['pg_backrest'][0]`, so a 3-node-only inventory fails.
- **Sizing refuses on small VMs** (guard rails). The lab is 2 vCPU/2 GB; production
  needs more. Override with `sz_cores_override` / `sz_ram_mb_override`.
- **Linters are not installed system-wide**: `yamllint`/`ansible-lint` via `pip`,
  `shellcheck` via `apt` or Docker (`koalaman/shellcheck:stable`).
- **No `LICENSE` file** exists although README says MIT (see risks in the PR).

## Further reading
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — components, data flow, decisions
- [docs/DOMAIN.md](docs/DOMAIN.md) — glossary (Patroni, DCS, quorum commit, RPO/RTO…)
- [docs/decisions/](docs/decisions/) — ADRs for the access layer and commit mode
- [docs/README.md](docs/README.md) — full doc index
- [tests/README.md](tests/README.md) — every test and lab harness
- [docs/operations/r1-access-layer-validation.md](docs/operations/r1-access-layer-validation.md) — measured gates
- [docs/architecture-roadmap.md](docs/architecture-roadmap.md) — the migration plan (R0–R4)
