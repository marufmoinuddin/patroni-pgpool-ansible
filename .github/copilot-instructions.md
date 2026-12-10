# Copilot instructions

**The canonical guide is [`AGENTS.md`](../AGENTS.md) — read it before making changes.**
This file is only a pointer plus the few facts that matter most for inline suggestions.

## What this repo is

Ansible playbooks deploying a 3-node PostgreSQL 16 HA cluster: Patroni + etcd (data
plane), HAProxy + PgBouncer + keepalived (access plane), pgBackRest (backup). Targets
Debian/Ubuntu and RHEL/CentOS Stream 9. **pgpool-II was removed and must not return.**

## Non-negotiables

- **FQCN modules only**: `ansible.builtin.copy`, never bare `copy:`.
- **Distro branching**: `when: ansible_os_family == "Debian"` / `== "RedHat"`.
- **Task names are sentence case and describe the outcome.**
- **Handlers**: `Restart <service>`.
- **Secrets** live only in `variables.yaml` (gitignored) — never inline a password in a
  task, unit file, or commit.
- Comments explain **why**; include the incident/measurement when non-obvious.

## Verify before you finish (CI parity)

```bash
for p in playbooks/*.yml site.yml; do ansible-playbook --syntax-check -i hosts.ini.example "$p"; done
yamllint -c .config/.yamllint .
shellcheck -S error $(find . -path ./.git -prune -o -name '*.sh' -print)
ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/sizing_selftest.yml
ansible-playbook -i tests/access_layer_test_inventory/hosts.yml tests/access_layer_selftest.yml
ansible-playbook -i tests/r3_invariants_inventory/hosts.yml tests/r3_decommission_selftest.yml
```

## Do not

- Re-run `playbooks/03_Configure_Patroni.yml` against an existing cluster (destructive).
- Reorder the plays in `site.yml` — 08 → 10 → 06 is load-bearing.
- Hand-edit `group_vars/all/sizing.yml` (override per-group) or committed evidence in
  `tests/results/**`.
- Change the `:5000/:5001/:5002` and `:6432/:6433` port contract without asking.
- Commit `variables.yaml`, `hosts`, or `tls/`.
