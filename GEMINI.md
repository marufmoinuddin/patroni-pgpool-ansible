# GEMINI.md

The canonical agent guide for this repository is [`AGENTS.md`](AGENTS.md). Read it
first — it contains the commands, conventions, boundaries and gotchas in full.

Highlights only (do not treat this file as complete):

- Pure Ansible repo; deploy with `ansible-playbook -i hosts site.yml`.
- Cluster-free verification: `tests/sizing_selftest.yml`,
  `tests/access_layer_selftest.yml`, `tests/r3_decommission_selftest.yml`.
- `playbooks/03_Configure_Patroni.yml` is bootstrap-only and refuses to re-run on an
  existing cluster.
- pgpool-II was removed (roadmap R3) and CI enforces that it stays removed.
