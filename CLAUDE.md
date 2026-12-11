@AGENTS.md

# Claude-specific notes

The canonical agent guide is [`AGENTS.md`](AGENTS.md) (imported above). Two things
worth repeating because they cause the most damage here (three, counting the last one):

- `playbooks/03_Configure_Patroni.yml` is a **bootstrap** playbook and refuses to
  re-run over an existing cluster. Editing it does **not** update a running cluster.
- Public CI (`.github/workflows/ci.yml`) runs a syntax check on every playbook and `yamllint`;
  `ansible-lint` is advisory. The cluster-free suites live in the maintainer-local, gitignored
  `tests/` (a symlink to `.internal/tests`); run them when present, especially
  `tests/manual_selftest.sh`, the drift check for `docs/deployment/manual.md`.
- `docs/deployment/manual.md` is a **supported by-hand deployment and day-2 path** (the user asked
  for it so operators who do not use Ansible can follow the repo). Any change that alters what lands
  on a host updates it in the same change; never delete or shrink it while pruning docs. The rules
  (derive from the playbook, re-diff the config blocks against the rendered templates, say what was
  not run) are in AGENTS.md Gotchas.
