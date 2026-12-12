#!/usr/bin/env bash
# Control-node preflight for the lab. Read-only: it changes nothing anywhere.
# Run from the repository root before the first playbook:
#
#   tests/lab/preflight.sh [inventory]        (default inventory: hosts)
#
# Exit status: 0 = everything needed is in place, 1 = at least one check failed,
# so a bad setup costs seconds instead of a half-finished install.
# shellcheck disable=SC2015,SC2016,SC2001  # `A && ok || bad` is intended: ok never fails
set -u
export ANSIBLE_DEPRECATION_WARNINGS=False PYTHONWARNINGS=ignore ANSIBLE_LOCALHOST_WARNING=False

INV="${1:-hosts}"
fail=0
ok()   { printf '  ok    %s\n' "$*"; }
bad()  { printf '  FAIL  %s\n' "$*"; fail=1; }
warn() { printf '  warn  %s\n' "$*"; }

echo "== control node"
if command -v ansible-playbook >/dev/null 2>&1; then
    ver="$(ansible-playbook --version | head -1 | grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)?' | head -1)"
    major="${ver%%.*}"; rest="${ver#*.}"; minor="${rest%%.*}"
    if [ "${major}" -gt 2 ] || { [ "${major}" -eq 2 ] && [ "${minor}" -ge 16 ]; }; then
        ok "ansible-core ${ver} (2.16 or newer needed)"
    else
        bad "ansible-core ${ver} is older than 2.16"
    fi
else
    bad "ansible-playbook not found"
fi

if ansible-galaxy collection list 2>/dev/null | grep -q '^ansible.posix'; then
    ok "collection ansible.posix installed"
else
    bad "collection ansible.posix missing: ansible-galaxy collection install -r collections/requirements.yml"
fi

echo "== files"
[ -f "${INV}" ] && ok "inventory ${INV}" || bad "inventory ${INV} not found (cp hosts.ini.example hosts)"
if [ -f variables.yaml ]; then
    ok "variables.yaml present"
    if head -1 variables.yaml | grep -q '^\$ANSIBLE_VAULT'; then
        warn "variables.yaml is vault-encrypted: placeholder passwords are checked by playbook 00 instead"
    elif grep -q 'CHANGE_ME' variables.yaml; then
        bad "variables.yaml still contains CHANGE_ME placeholders: $(grep -c 'CHANGE_ME' variables.yaml) line(s)"
    else
        ok "no CHANGE_ME placeholders"
    fi
else
    bad "variables.yaml not found (cp variables.yaml.example variables.yaml, then fill it in)"
fi

[ -f "${INV}" ] || exit 1

echo "== inventory"
groups_json="$(ansible-inventory -i "${INV}" --list 2>/dev/null)" || { bad "inventory does not parse"; exit 1; }
count() { python3 -c "import json,sys; d=json.load(sys.stdin); print(len(d.get('$1',{}).get('hosts',[])))" <<<"${groups_json}"; }
n_pg="$(count pg_nodes)"; n_bk="$(count pg_backrest)"; n_et="$(count etcd_nodes)"
[ "${n_pg}" -eq 3 ] && ok "pg_nodes: 3 hosts" || bad "pg_nodes has ${n_pg} hosts (this stack expects 3)"
[ "${n_bk}" -ge 1 ] && ok "pg_backrest: ${n_bk} host(s)" || bad "pg_backrest has no host"
if [ "${n_et}" -gt 0 ]; then
    [ $((n_et % 2)) -eq 1 ] && ok "etcd_nodes: ${n_et} hosts (odd)" || bad "etcd_nodes has ${n_et} hosts; use an odd number"
fi

echo "== reachability and clocks (one ansible call per check, all nodes)"
n_all=$((n_pg + n_bk + n_et))
ping_out="$(ansible -i "${INV}" all -m ansible.builtin.ping 2>&1)"
if [ "$(grep -c '| SUCCESS' <<<"${ping_out}")" -eq "${n_all}" ]; then
    ok "SSH and Python reachable on all ${n_all} nodes"
else
    bad "some nodes are unreachable:"; grep -E 'UNREACHABLE|FAILED' <<<"${ping_out}" | sed 's/^/        /'
fi

clock_out="$(ansible -i "${INV}" all -m ansible.builtin.command -a 'timedatectl show -p NTPSynchronized --value' 2>&1)"
if [ "$(grep -c '^yes$' <<<"${clock_out}")" -eq "${n_all}" ]; then
    ok "NTP synchronised on every node"
else
    bad "NTP is not confirmed on every node (playbook 00 refuses an unsynchronised clock):"
    grep -E 'UNREACHABLE|FAILED|^no$' <<<"${clock_out}" | sed 's/^/        /'
fi

os_out="$(ansible -i "${INV}" all -m ansible.builtin.setup -a 'filter=ansible_distribution*' 2>/dev/null | grep -E '"ansible_distribution(_major_version)?"' | sed 's/^ *//' | sort | uniq -c)"
if [ -n "${os_out}" ]; then echo "  info  operating systems:"; sed 's/^/        /' <<<"${os_out}"; fi

echo "== offline checks"
if python3 -m unittest discover -s tests -q >/dev/null 2>&1; then
    ok "unit, render and fuzz tests pass"
else
    bad "offline tests fail: run python3 -m unittest discover -s tests"
fi

echo
if [ "${fail}" -eq 0 ]; then echo "PREFLIGHT OK"; else echo "PREFLIGHT FAILED"; fi
exit "${fail}"
