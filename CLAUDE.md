@AGENTS.md

# Claude-specific notes

The canonical agent guide is [`AGENTS.md`](AGENTS.md) (imported above). Two things
worth repeating because they cause the most damage here:

- `playbooks/03_Configure_Patroni.yml` is a **bootstrap** playbook and refuses to
  re-run over an existing cluster. Editing it does **not** update a running cluster.
- CI (`.github/workflows/ci.yml`) defines "passing": syntax check on every playbook,
  `yamllint`, `shellcheck`, and the three cluster-free suites under `tests/`.
  `ansible-lint` is advisory only.
