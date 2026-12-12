# Lab runbook (3 DB nodes + 1 backup node)

Nothing in this repository has been run on a real cluster since the autotune work, so the first run is a test of the playbooks as much as of the cluster. Go in order, stop at the first failure, and keep every output. Each phase says what to run, what a pass looks like, and what to save.

Save everything under one folder, for example `lab-run-1/`, and name files after the phase (`L2-site.log`). Keep raw logs out of git.

## L0. Before you touch a node

```bash
pip install ansible-core && ansible-galaxy collection install -r collections/requirements.yml
cp hosts.ini.example hosts && cp variables.yaml.example variables.yaml     # edit both
tests/lab/preflight.sh                                                     # must end with PREFLIGHT OK
```

Pass: `PREFLIGHT OK`. The script checks ansible-core 2.16+, `ansible.posix`, no `CHANGE_ME` left, the inventory shape (3 DB nodes, one backup node, an odd number of etcd witnesses), SSH and Python on every node, NTP on every node, and the offline tests.

## L1. Measure and derive, install nothing

```bash
ansible-playbook -i hosts playbooks/00_Autotune.yml 2>&1 | tee lab-run-1/L1-autotune.log
cp .autotune/derived.json lab-run-1/L1-derived.json
```

Read the summary at the end and check it against what you know about the VMs:
- cores and RAM equal the smallest node (and any cgroup limit);
- the RTT looks like your network (about 1 ms on one host), and the Patroni profile is `lan`;
- `fsync_ms` is a number, not `null`. A `null` means the write test could not run on that node;
- `Notes` is empty, or explains itself;
- `max_connections`, `shared_buffers` and `num_init_children` are what you would pick by hand.

A VM sold as "4 GB" reports about 3650 MB; the calculator accepts that (floor 3584 MB). Application roles that must log in through the VIP go in `pgpool_app_users`, or pgpool says `pool_passwd file does not contain an entry`.

Pass: no refusal, and you agree with the numbers. A refusal names its cause (mixed hardware, clock, RTT, too little disk); fix the cause, not the calculator. **Save** the log and `derived.json`.

## L2. Deploy, one playbook at a time

Running them separately tells you which playbook broke. Use the same `-i hosts` and add `--ask-vault-pass` if `variables.yaml` is encrypted. Add `-e fresh_install=true` on the very first deploy only.

```bash
set -o pipefail
for p in 01_Install_Percona 02_Configure_Etcd 03_Configure_Patroni 04_Configure_Pgpool 05_Configure_Pgbackrest 06_Configure_Cluster_Health 08_Apply_Sizing; do
  ansible-playbook -i hosts playbooks/$p.yml 2>&1 | tee lab-run-1/L2-$p.log || break
done
```

Pass: every recap shows `failed=0 unreachable=0`. **If one fails:** save the log, run `ansible-playbook … -vvv` for that playbook only, and send me the failing task and its output. Do not edit the playbook on the node.

Things that have never run and are most likely to need a small fix: the playbook 00 shell measurements, the sysctl and hugepage task in 03, the live database recount in 04, the new timers in 05 and 06.

## L3. Is the cluster what the calculator said?

```bash
tests/lab/p8_verify.sh .autotune/derived.json db1 db2 db3 2>&1 | tee lab-run-1/L3-verify.log
```

Pass: derived and live values agree, `pending_restart=0` on every node, drift reports none. Then check by hand:

```bash
patronictl -c /etc/patroni/patroni.yml list                    # one Leader, two Streaming, lag 0
patronictl -c /etc/patroni/patroni.yml show-config             # ttl 20, loop_wait 5, retry_timeout 5 on a LAN
sudo -u postgres psql -c "show password_encryption"            # scram-sha-256
pcp_watchdog_info -h localhost -p 9898 -U <pcp_user> -w        # a leader and quorum
psql -h <vip> -p 9999 -U postgres -c "select 1"                # works through the VIP
```

The playbook 08 log (`L2-08_Apply_Sizing.log`) must say `All login roles use SCRAM.` and report no drift.

**Save** the L3 log, the `show-config` output, and `grep -i huge /proc/meminfo` from each node. Check the hugepages line: `HugePages_Total` should be near the derived `vm.nr_hugepages`, and `HugePages_Free` should drop after PostgreSQL starts. If `Total` is much smaller, the allocation failed and PostgreSQL is running on normal pages (`huge_pages: try` allows that).

## L4. Calibrate the estimates

Put a realistic load through the VIP for 10 minutes (your application, or `tests/scripts/app_simulator.py`), then on each DB node:

```bash
sudo -u postgres tests/lab/measure_estimates.sh                # average RSS per backend; the calculator assumes 10 MB
free -m; sudo -u postgres psql -c "select count(*) from pg_stat_activity"
```

**Save** the output with the connection count. If the per-backend figure is well above 10 MB, or free memory is under the 10% OS reserve, tell me the numbers and I will change the constants.

## L5. The timers

Run each once by hand so a failure shows now, not on Sunday at 05:00:

```bash
# on the backup node
sudo systemctl start pgbackrest-restore-test.service && journalctl -u pgbackrest-restore-test -n 20 --no-pager   # MODE=verify
# on a REPLICA (on the primary it prints "skipped" and exits 0)
sudo systemctl start pgbackrest-restore-test.service && journalctl -u pgbackrest-restore-test -n 30 --no-pager   # MODE=restore
# on every DB node
sudo systemctl start pg-config-drift.service && journalctl -u pg-config-drift -n 20 --no-pager
systemctl list-timers 'pgbackrest*' 'pg-config*' 'patroni*' 'cluster-health*'
```

Pass: the verify run says `OK: repository verified`; the replica restore says `OK: latest backup restored, started and answered a query` and leaves nothing in `/var/tmp`; the drift run says `no drift`. Run the backup first (`sudo -iu postgres pgbackrest --stanza=<scope> --type=full backup` on the backup node if play 05 did not already) or there is nothing to restore. **Save** the journal output.

## L6. Failover (use the existing harness)

Start these on a separate host first and leave them running for the whole test:

```bash
tests/scripts/splitbrain_probe.sh <db1-ip> <db2-ip> <db3-ip>
tests/scripts/canary_writer.sh          # see tests/README.md for the one-time canary setup
```

Then, in order: a planned switchover (`patronictl switchover`), a kill of the primary's Patroni, a reboot of the primary VM, and a loss of one replica. `tests/scripts/failover_test_harness.sh` drives these with a dry run by default. After each:

```bash
tests/scripts/canary_analyze.sh
```

Also check that pgpool only pools (it must never act on PostgreSQL). On every pgpool node run `grep -E '^(failover|failback|follow_primary)_command|^auto_failback|^search_primary' /etc/pgpool-II/pgpool.conf` (or `/etc/pgpool2/`); the three commands must be empty. After each event look at `pcp_node_info` on the VIP holder: the new primary must be `primary`, and a returning standby should be re-attached by `auto_failback` within about `auto_failback_interval` (15 s) after it streams. Note how long read replicas stayed detached after the clean switchover. `failover.sh` and `follow_master.sh` must no longer exist in the pgpool config dir.

Measured on the first lab run: switchover 3 - 4 s, primary postgres killed about 6 s, a powered-off primary or VIP holder 22 - 29 s, a powered-off standby 2.5 s with `synchronous_mode: quorum`. Start the canary writer with `/bin/bash script` under `systemd-run` (SELinux refuses to execute scp'd scripts directly). Do not use `pkill -f` over ssh; it kills your own command line.

Pass: **zero** lost acknowledged commits, no sample with two writable nodes, the write gap roughly `ttl + loop_wait` (about 25 s on a LAN) or less, pgpool routes to the new primary, and the VIP stays reachable. **Save** the canary analysis and the split-brain log for every run.

## L7. Switch the risky options on, one at a time

Re-run playbook 00 and the affected playbook after each change, check, and only then do the next. If one breaks, set it back and tell me the log.

1. **`huge_pages: on`.** Only if L3 showed the allocation succeeded on all nodes. Change it in `playbooks/03_Configure_Patroni.yml`, re-run 03, restart replicas first (`patronictl restart <scope> <member> --pending`). If PostgreSQL does not start, the reserve was too small; send me `HugePages_Total` and `shared_memory_size_in_huge_pages` (`sudo -u postgres <pg_bin>/postgres -C shared_memory_size_in_huge_pages -D <data_dir>` on a stopped replica).
2. **`pgpool_encrypt_passwords: true`.** Set it in `variables.yaml`, re-run 04. Check that pgpool starts on every node, that `psql -h <vip> -p 9999` still works, that `pool_passwd` lines start with `AES`, and that the second run of 04 does not restart pgpool. This is the least tested change in the repository.
3. **A second `pg_version`.** Not now. Do it after the rest passes, on fresh VMs.

## L8. Re-running is safe

```bash
ansible-playbook -i hosts site.yml 2>&1 | tee lab-run-1/L8-rerun.log
```

Pass: `failed=0`, and nothing that should be stable changes: no pgpool or Patroni restart, no new `derived.json` values, no timer rewrites. Any `changed` task is worth a look; save the recap and send me the list.

## Resetting the VMs between attempts

Playbook 01 purges the PostgreSQL, Patroni, etcd and pgpool installations only when you ask, and playbooks 02 and 03 refuse to wipe a healthy cluster. For a clean slate:

```bash
ansible-playbook -i hosts site.yml -e fresh_install=true -e etcd_force_reset=true
```

That destroys the data directories, the etcd data and the DCS keys on every node, so it is for a lab only. The backup repository on the backup node is **not** removed (`/postgres/pgbackup` or your `repo_path`); delete it by hand if you want a clean backup history, and remove `.autotune/` on the control node to force a fresh measurement. If a run was interrupted in the middle, a VM snapshot taken before L2 is faster and safer than any playbook.

## What to send back

The whole `lab-run-1/` folder, or at least: the L1 summary and `derived.json`; the recap of every playbook; any failing task with its output; the L3 verify log and hugepage lines; the L4 memory numbers; the L5 journals; the L6 canary and split-brain results; and the L8 recap. With that I can fix the playbooks, tune the constants, and tell you what is proven and what is still untested.
