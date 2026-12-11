# AGENTS.md

## Project overview
Ansible playbooks that deploy a production-grade **3-node PostgreSQL 16 HA cluster**:
Patroni + etcd for the data plane, **HAProxy + PgBouncer + keepalived** for the access
plane, pgBackRest for backup/PITR. Targets Debian/Ubuntu and RHEL/CentOS Stream 9.
Consumers are DBAs/ops engineers running telco-grade clusters. **Two deployment methods are
supported and must stay equivalent:** the Ansible playbooks, and the by-hand path in
[`docs/deployment/manual.md`](docs/deployment/manual.md) for operators who do not use Ansible
(see the Gotcha "The manual path is a supported method"). **pgpool-II is NOT part
of the stack** — removed in roadmap "R3", and CI enforces it stays gone.

## Quick start
Prerequisites: `python3` + `pip`, network access to target hosts, SSH root keys
(`ansible.cfg` uses `become=true` / `user=root`). No package.json/lockfile — this is a
pure Ansible repo; the "package manager" is `pip` + `ansible-galaxy`. CI installs the
latest `ansible-core`; verified locally with **ansible-core 2.22.1 / Python 3.14.10**.
`TODO: minimum supported ansible-core / Python version is not pinned, and cannot be
derived from the cluster-free suites.` Evidence (2026-12-10, `python:3.11/3.12/3.9-slim`
containers, repo mounted read-only): the full syntax-check loop plus the three
selftests pass on ansible-core **2.12.10, 2.13.13, 2.14.18, 2.15.13, 2.16.20, 2.17.14,
2.18.20, 2.19.15, 2.20.12, 2.21.7** — so they do not discriminate between versions
(they never execute a module against a host). The harness can fail (breaking
`bind *:5001` made `access_layer_selftest` fail). Versions on record for the lab:
2.16.3 (control node, 2026-12-09 audit) and 2.22.1 (local); which one drove the
from-scratch `site.yml` run is not recorded. A floor needs a from-scratch `site.yml`
run per candidate version.

```bash
pip install ansible-core
ansible-galaxy collection install -r requirements.yml   # ansible.posix (playbook 04)
cp variables.yaml.example variables.yaml                # then edit ALL CHANGE_ME_* values
cp hosts.ini.example hosts                              # then set real IPs
ansible-playbook -i hosts site.yml                      # full deploy
```

`site.yml` deploys 13 plays in a **fixed order** (see Gotchas — order matters).

## Commands
Rows marked "local" use the maintainer-local `tests/` (see Testing); public CI runs only syntax-check, yamllint and ansible-lint.

| Task | Command |
|------|---------|
| Install deps | `pip install ansible-core && ansible-galaxy collection install -r requirements.yml` |
| Env setup | `cp variables.yaml.example variables.yaml && cp hosts.ini.example hosts` |
| Deploy everything | `ansible-playbook -i hosts site.yml` |
| Deploy one playbook | `ansible-playbook -i hosts playbooks/09_Deploy_HAProxy_PgBouncer.yml` |
| Syntax-check (all) | `for p in playbooks/*.yml site.yml; do ansible-playbook --syntax-check -i hosts.ini.example "$p"; done` |
| Test (local) — sizing (no cluster) | `ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/sizing_selftest.yml` |
| Test (local) — access-layer contract | `ansible-playbook -i tests/access_layer_test_inventory/hosts.yml tests/access_layer_selftest.yml` |
| Test (local) — R3 invariants | `ansible-playbook -i tests/r3_invariants_inventory/hosts.yml tests/r3_decommission_selftest.yml` |
| Test (local) — Patroni config / converge | `ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/patroni_config_selftest.yml` |
| Test (local) — day-2 gate + invariants | `ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/day2_selftest.yml` |
| Test (local) — fullpath parser | `tests/fullpath/selftest.sh` |
| Test (local) — manual.md drift check | `tests/manual_selftest.sh` (renders the real templates, diffs every block in the manual, then mutation-tests itself) |
| Test (local) — full path (Docker, **privileged**, advisory) | `tests/fullpath/run.sh all` (teardown: `tests/fullpath/run.sh down`) |
| Day-2 (live cluster, on demand) | `ansible-playbook -i hosts playbooks/10_Converge_Patroni.yml --check --diff` — see the README "Day-2 operations" section |
| Test (local) — integration (Docker) | `ansible-playbook -i tests/integration/hosts.yml tests/integration/render-configs.yml && ./tests/integration/run.sh up` (teardown: `./tests/integration/run.sh down`) |
| Lint YAML | `yamllint -c .config/.yamllint .` |
| Lint shell (local, covers the maintainer `tests/` scripts) | `shellcheck -S error $(find . -path ./.git -prune -o -name '*.sh' -print)` |
| Lint Ansible (advisory) | `ansible-lint --offline --config-file .config/ansible-lint.yml playbooks site.yml` |
| Format | *None configured.* No formatter exists in this repo. |
| Type-check | *N/A.* No type checker; no application code. |
| DB migrate / seed | *N/A.* No app schema/migrations. Only `pgbouncer.get_auth()` is created (playbook 09). |

Each suite is one playbook; use `--tags`/`--limit` where present, else run the whole
file (fast, no cluster needed).

## Project structure
```
site.yml                     # master playbook: imports playbooks/ in fixed order
ansible.cfg                  # inventory=hosts, become=true(root), roles_path=roles
hosts.ini.example            # inventory template (groups: pg_nodes, pg_backrest, [etcd_nodes] optional)
variables.yaml.example       # ALL tunables + secrets (copy -> variables.yaml, gitignored)
playbooks/                   # 01 install, 02 etcd, 03 Patroni, 04 pgBackRest, 05 health,
                             # 06 PMM(disabled), 07 sizing, 08 TLS, 09 access layer
                             # Numbers are contiguous: the pgpool playbook (old 04) was deleted in
                             # R3 and the gap closed on 2026-12-11 (old 05-19 became 04-18).
                             # 10-18 = DAY-2 (R5): converge, rolling update, reinit, PITR,
                             # replace node/etcd, rotate certs, major upgrade/rollback.
                             # On demand; NOT imported by site.yml.
roles/pg_sizing/             # computes every tunable from CPU/RAM facts; renders the one
                             # sized-parameter fragment shared by bootstrap and converge
roles/patroni_config/        # the one patroni.yml template + state-based DCS apply (03 and 10)
roles/pg_cluster_facts/      # read-only discovery + the fail-closed day-2 health gate
roles/pg_lifecycle/          # shared day-2 steps (ordering, switchover-away, etcd swap, ...)
group_vars/all/sizing.yml    # COMPUTED sizing formulas — DO NOT EDIT (see header)
group_vars/all/sizing_inputs.yml  # sizing INPUTS (workload knobs) — edit here
tests/                       # cluster-free suites + canary/probe tools (maintainer-local; see Testing)
tests/integration/           # container test: real configs -> HAProxy -> PgBouncer -> PG
tests/fullpath/              # site.yml x2 in 4 systemd containers (privileged; advisory CI)
docs/                        # ARCHITECTURE.md + deployment/manual.md (the only docs kept in the public repo)
.config/                     # yamllint + ansible-lint configs
```
No monorepo/workspaces. Lab evidence records (`tests/results/`, gitignored, maintainer-local)
are not part of the public tree. All shell logic lives **inline in playbooks**
(e.g. playbook 05 embeds `cluster_health.sh`); there is no `files/` directory.

## Architecture (brief)
Client → **VIP** (var `haproxy_vip_address`, default `.201`) → HAProxy (`:5000` writes / `:5001` reads / `:5002` session)
→ PgBouncer (`:6432` txn, `:6433` session) → PostgreSQL primary/replicas.
**Patroni + etcd** own leadership; HAProxy asks each node's Patroni REST API (`:8008`)
`GET /primary` every 1s (`inter 1s fall 2`). **keepalived floats the VIP on HAProxy
health, deliberately NOT on DB leadership.** Sizing is computed from hardware facts and
pushed to the Patroni DCS, so it survives reboots.

Full detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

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
**The test suites are not part of the public repository.** They live in the maintainer's checkout
under `.internal/tests/` (gitignored), reachable as `tests/` through a gitignored symlink, and are
documented in `tests/README.md` there. Public CI runs only the syntax check, `yamllint` and
`ansible-lint`. If `tests/` is absent in your checkout, skip the suite commands below, say so, and
rely on the syntax check, `yamllint` and `--check --diff` on a staging cluster.
- **Cluster-free**: `sizing_selftest.yml` (3 hardware profiles via fake
  inventory), `access_layer_selftest.yml` (asserts the real rendered config blocks),
  `r3_decommission_selftest.yml` (fails if pgpool returns).
- **Container**: `tests/integration/` runs the real configs through Docker Compose.
- **Needs a live cluster**: `tests/scripts/` (canary writer/analyzer, split-brain probe, etcd fsync
  probe). Never run these from a DB node.
- Naming: `*_selftest.yml` assertions, `*_test/<name>_inventory/hosts.yml` fixtures.
- **Mutation-test new assertions**: break the thing, confirm the test fails. A test
  that cannot fail is not evidence — this repo has been bitten by exactly that.

## Workflow & definition of done
Before calling a change done, all must pass (the first two are public CI; the rest need the
maintainer-local `tests/`):
```bash
for p in playbooks/*.yml site.yml; do ansible-playbook --syntax-check -i hosts.ini.example "$p"; done
yamllint -c .config/.yamllint .
shellcheck -S error $(find . -path ./.git -prune -o -name '*.sh' -print)
ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/sizing_selftest.yml
ansible-playbook -i tests/access_layer_test_inventory/hosts.yml tests/access_layer_selftest.yml
ansible-playbook -i tests/r3_invariants_inventory/hosts.yml tests/r3_decommission_selftest.yml
ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/patroni_config_selftest.yml
ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/day2_selftest.yml
tests/fullpath/selftest.sh && tests/scripts/canary_writer_selftest.sh
tests/manual_selftest.sh
```
- **Manual path**: if the change alters what ends up on a host, `docs/deployment/manual.md` is
  updated in the same change; `tests/manual_selftest.sh` (maintainer-local) re-diffs its config blocks against the
  rendered templates and fails on drift (Gotchas: "The manual path is a supported method").
- **Commits**: Conventional Commits with optional scope — `fix(09): ...`, `docs: ...`,
  `test(fsync): ...`, `feat!: ...` (breaking). Body explains the why and the evidence.
- **Branches**: `feature/<slug>`, `fix/<slug>`, `docs/<slug>`.
- **PRs**: no template or CODEOWNERS in repo. Describe the failure being fixed and the
  measurement/evidence that proves the fix — state what you ran, not just what you changed.
- `ansible-lint` is **advisory** (`continue-on-error`) with ~115 known findings
  (`ignore-errors`, `no-changed-when`, `run-once`). Don't "fix" them by claiming
  idempotency that isn't real; that needs a per-task review of its own.

## Boundaries
- ✅ **Always**: run the cluster-free suites before committing; keep FQCN; pass
  `when: ansible_os_family`; bump both `variables.yaml.example` and docs when a var changes;
  **update `docs/deployment/manual.md` in the same change** as any playbook, role, template,
  unit, port, path or default that changes what lands on a host.
- ⚠️ **Ask first**: adding a dependency/collection; changing `site.yml` play order;
  editing `group_vars/all/sizing.yml` formulas; touching `.github/workflows/ci.yml`;
  any change to the `:5000/:5001/:5002` + `:6432/:6433` port contract.
- 🚫 **Never**: commit `variables.yaml`, `hosts`, `tls/` or any key/password;
  re-run `playbooks/03_Configure_Patroni.yml` on a live cluster (destroys it — see
  Gotchas); re-introduce pgpool; edit `group_vars/all/sizing.yml` (override per-group)
  or lab evidence; delete or shrink `docs/deployment/manual.md` when pruning
  docs (it is a supported deployment method, not a tutorial).

## Gotchas
- **The manual path is a supported method, not an afterthought.** `docs/deployment/manual.md`
  lets an operator who prefers to type every step build the same cluster `site.yml` builds
  (its phases follow `site.yml`: 01 → 02 → 03 → 04 → 07 → 09 → 05, plus optional TLS 08 and PMM
  06) and run it afterwards with by-hand versions of playbooks `10`–`18` (its Part B). The user
  asked for this explicitly so that "old generation" operators can keep up with the repo. Therefore:
  - **Any change that alters what ends up on a host** — a playbook task, role or template, systemd
    unit, port, path, default, a `variables.yaml.example` setting, or a playbook being added,
    renumbered or removed — **updates `manual.md` in the same change.** A new playbook gets a manual
    section (or a Part B procedure).
  - **Derive, never invent.** Every command comes from the playbook task it mirrors (cite the
    playbook in the heading). If you have not derived a step from the playbook, do not write it.
  - **Config blocks must equal what the real templates render** for the example values.
    `tests/manual_selftest.sh` (maintainer-local) does this: it renders the real templates, diffs every
    block in the manual (comments and blank lines dropped; `patroni.yml` as parsed YAML) and
    mutation-tests itself. A new file block in the manual needs a `check(...)` line in
    `tests/manual/check_manual.py`. Recompute the sizing example when a formula changes (it must
    keep matching `tests/sizing_selftest.yml`).
  - **Scripts that exist only inside a playbook (`05`) are extracted by the snippet in the manual,
    not pasted**, so they cannot drift; keep its placeholder table current.
  - **Say what has not been run.** The hand transcription has not been run end to end on a
    cluster and nothing in it was tried on RHEL; keep that statement true, and never present the
    manual path as production-proven.
  - Keep the `# BEGIN/END ANSIBLE MANAGED BLOCK` lines in the manual's `patroni.yml`: without them
    playbook `10` appends a second block to a hand-built file.
- **Play order is load-bearing.** `07` (sizing) → `09` (access layer) → `05` (health
  monitor). The monitor checks access-layer units/ports, so running it earlier makes a
  fresh build report CRITICAL. CI asserts this order.
- **`03_Configure_Patroni.yml` intentionally REFUSES to re-run** if `patroni.yml` or a
  data dir exists (it would need `fresh_install: true`, which destroys the cluster).
  Consequence: **playbook edits never reach an existing cluster.** Fix live config
  surgically (backup → edit → validate YAML → `systemctl reload patroni`); day-2
  parameter changes go via the DCS (`patronictl edit-config`, or playbook `07`).
- **After any reboot**, verify the fleet: `/run` is tmpfs, so `pgbouncer@*` needs
  `RuntimeDirectory=pgbouncer/%i` to recreate `/run/pgbouncer` (already in the unit —
  it was a real bug). Check with `systemctl is-active pgbouncer@txn-1`.
- **Day-2 changes go through playbooks `10`–`18`, never through `03`.** `10` re-renders
  `patroni.yml` from the same template `03` uses and applies only the DCS keys that
  differ. `bootstrap.dcs` is read once, at init. Playbooks `10`–`18` were each run **once on a 3-node
  lab clone** (2026-12-10/11, Debian 12, PG16→17, under the canary). That is not production proof: no RHEL, no PG18 to
  completion, no dedicated etcd witness hosts. Do not describe them as production-proven and
  do not invent lab results; state only what the README "Status" section says was run. Do not add them to `site.yml`
  (`tests/day2_selftest.yml` fails if you do).
- **Every day-2 playbook starts with the health gate** (`roles/pg_cluster_facts`,
  `assert_healthy`) and runs one node at a time, replicas first, leader last via
  switchover. A new day-2 playbook must do the same; the selftest checks it.
- **`patroni.service` has `Requires=etcd.service`**: restarting etcd on a DB node restarts
  Patroni and PostgreSQL there. Never put an etcd restart in a "zero-downtime" step (16 used to
  and moved the timeline). etcd re-reads its certificate files on every handshake, so certificate
  rotation needs no restart.
- **Playbooks that stop Patroni set `/etc/patroni/maintenance.flag`**; the self-heal timer
  (playbook 05) skips while it is fresh (120 min). A new playbook that stops Patroni must hold and
  release it (`roles/pg_lifecycle/tasks/self_heal_*.yml`); `tests/day2_selftest.yml` checks.
- **TLS from scratch is 01 → 08 → `site.yml`** (08 needs the `postgres` user from 01, `site.yml`
  does not include 08); `etcd_endpoints` must then be `https://`. Enabling TLS on a running
  plaintext cluster is not supported by any playbook.
- **The canary and split-brain scripts take their targets from the environment** (`PGHOST`,
  `PGPORT`, `PG_NODES`, ...; read each script's header). Point them at the cluster you mean and
  never run them from a DB node.
- **A check that cannot fail is not evidence.** A failover campaign once "passed" 3/3 failovers with no
  node killed, and the split-brain probe once passed blind. When you add a gate, break the thing
  and watch it go red (several `*_selftest` files do this on purpose).
- **Sizing needs facts from all DB nodes** (the template is rendered from every node's
  CPU/RAM) or `sz_cores_override` / `sz_ram_mb_override`. `pg_max_slot_wal_keep_size`
  was removed from `variables.yaml.example`; override via `sz_pg_slot_keep_gb`.
- **A converge never overwrites `archive_mode` / `archive_command` / `restore_command`**
  (owned by `04`; list in `patroni_dcs_unmanaged_parameters`).
- **Jinja templates that emit YAML need `#jinja2: trim_blocks:True, lstrip_blocks:True`**
  and a render test. The old inline block in `03` produced invalid YAML under
  `patroni_synchronous_mode_strict: true`.
- **In `assert: that:`, quote any item containing `: `** or it parses as a mapping
  ("Conditional expressions must be strings").
- **`.gitignore` ignores files named `hosts` / `hosts.ini`** — name test inventories
  `inventory.ini` or `hosts.yml`.
- **`patronictl edit-config` uses `--apply FILE`, not `--apply-file`** (Patroni 4.x).
- **`04_Configure_Pgbackrest.yml` requires a `pg_backrest` host group** — the DB-node
  plays reference `groups['pg_backrest'][0]`, so a 3-node-only inventory fails.
- **Sizing refuses on small VMs** (guard rails). The lab is 2 vCPU/2 GB; production
  needs more. Override with `sz_cores_override` / `sz_ram_mb_override`.
- **Linters are not installed system-wide**: `yamllint`/`ansible-lint` via `pip`,
  `shellcheck` via `apt` or Docker (`koalaman/shellcheck:stable`).
- **No `LICENSE` file** exists although README says MIT (see risks in the PR).

## Further reading
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — components, data flow, decisions
- [docs/deployment/manual.md](docs/deployment/manual.md) — the by-hand deployment and day-2 path; **keep in lockstep with the playbooks**
- [tests/README.md](tests/README.md) — every test and tool

