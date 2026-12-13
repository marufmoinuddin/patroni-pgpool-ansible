"""Render the inline configuration templates offline and check the result.

Playbooks 03 and 04 hold patroni.yml and pgpool.conf as inline Jinja. They have
never been executed without a cluster, so this renders them with Ansible's own
templating engine, fed with the calculator's output and the values from
variables.yaml.example, then parses the result and compares it with the derived
values. It catches broken indentation, undefined variables and wrong key paths.

Skipped when ansible-core is not importable. Facts that playbooks create with
set_fact at run time are supplied in RUNTIME below.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(REPO, "filter_plugins"))
import pg_autotune as calc  # noqa: E402

try:
    import yaml
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar
    try:
        from ansible.template import trust_as_template  # ansible-core 2.19 and later
    except ImportError:  # 2.16 - 2.18: plain strings are templated without trust marking
        def trust_as_template(text):
            return text
    HAVE_ANSIBLE = True
except ImportError:  # pragma: no cover
    HAVE_ANSIBLE = False

NODES = ["db1", "db2", "db3"]
IPS = {"db1": "192.168.122.151", "db2": "192.168.122.152", "db3": "192.168.122.153"}

# Values the playbooks compute with set_fact before the template task runs.
RUNTIME = {
    "data_dir": "/postgres/data/16/pgcluster",
    "dcs_namespace": "service",
    "etcd_client_endpoints": "192.168.122.151:2379,192.168.122.152:2379,192.168.122.153:2379",
    "node_ip": IPS["db1"],
    "node_name": "db1",
    "pg_bin_dir": "/usr/lib/postgresql/16/bin",
    "pg_socket_dir": "/var/run/postgresql",
    "scope": "pgcluster",
    "pg_hba_bootstrap": ["local all all peer",
                         "host replication replicator 192.168.122.0/24 scram-sha-256",
                         "host all all 192.168.122.0/24 scram-sha-256"],
    "ansible_facts": {"os_family": "Debian"},
    "inventory_hostname": "db1",
    "ansible_host": IPS["db1"],
    "pgpool_conf_dir": "/etc/pgpool2",
    "pgpool_service_name": "pgpool2",
    "pgpool_log_dir": "/var/log/pgpool2",
    "vip": "192.168.122.200",
    "vip_interface": "eth0",
    "node_index": 0,
    "wd_authkey_resolved": "testkey",
    "if_cmd_path": "/usr/sbin",
    "arping_path": "/usr/sbin",
    "pgpool_secret_admin": "ADMINSECRET",
    "pgpool_secret_hc": "HCSECRET",
    "pgpool_secret_pg": "PGSECRET",
}


def node(name):
    return {"name": name, "cores": 8, "ram_mb": 32768, "cgroup_cpu_max": "max 100000",
            "cgroup_mem_max": "max", "storage": "ssd", "wal_gb": 50, "wal_free_gb": 50,
            "data_free_gb": 100, "ntp_synced": True, "rtt_max_ms": 1.0}


def derive(version):
    return {"pg_auto": calc.compute({"nodes": [node(n) for n in NODES], "pg_version": version,
                                     "backup_nodes": [node("bk")]})}


def task_arg(loader, playbook, task_name, module, arg):
    plays = loader.load_from_file(os.path.join(REPO, "playbooks", playbook))
    for play in plays:
        for task in play.get("tasks", []):
            if task.get("name") == task_name:
                return task[module][arg]
    raise AssertionError("task not found: " + task_name)


@unittest.skipUnless(HAVE_ANSIBLE, "ansible-core not installed")
class Render(unittest.TestCase):
    def render(self, text, extra, loader):
        variables = loader.load_from_file(os.path.join(REPO, "variables.yaml.example"))
        variables.update(RUNTIME)
        variables.update(extra)
        variables["hostvars"] = {n: {"ansible_host": IPS[n], "inventory_hostname": n} for n in NODES}
        variables["groups"] = {"pg_nodes": NODES, "etcd_nodes": [], "pg_backrest": ["bk"]}
        variables["pg_nodes"] = [{"name": n, "fqdn": n, "ip": IPS[n]} for n in NODES]
        return Templar(loader=loader, variables=variables).template(trust_as_template(text))

    def patroni(self, version):
        loader = DataLoader()
        derived = derive(version)
        block = task_arg(loader, "03_Configure_Patroni.yml", "Create Patroni configuration file",
                         "ansible.builtin.blockinfile", "block")
        return derived["pg_auto"], yaml.safe_load(self.render(block, derived, loader))

    def test_patroni_matches_derived_values(self):
        pg_auto, conf = self.patroni(16)
        dcs = conf["bootstrap"]["dcs"]
        params = dcs["postgresql"]["parameters"]
        self.assertEqual(dcs["ttl"], pg_auto["patroni"]["ttl"])
        self.assertEqual(dcs["loop_wait"], pg_auto["patroni"]["loop_wait"])
        self.assertEqual(dcs["retry_timeout"], pg_auto["patroni"]["retry_timeout"])
        self.assertEqual(int(params["max_connections"]), pg_auto["postgresql"]["max_connections"])
        self.assertEqual(int(params["max_worker_processes"]), pg_auto["postgresql"]["max_worker_processes"])
        self.assertEqual(float(params["random_page_cost"]), pg_auto["postgresql"]["random_page_cost"])
        self.assertNotIn("io_workers", params)

    def test_version_extras_reach_patroni_only_when_present(self):
        _, conf17 = self.patroni(17)
        _, conf18 = self.patroni(18)
        self.assertNotIn("io_workers", conf17["bootstrap"]["dcs"]["postgresql"]["parameters"])
        self.assertEqual(int(conf18["bootstrap"]["dcs"]["postgresql"]["parameters"]["io_workers"]), 3)

    def test_synchronous_mode_values(self):
        loader = DataLoader()
        derived = derive(16)
        block = task_arg(loader, "03_Configure_Patroni.yml", "Create Patroni configuration file",
                         "ansible.builtin.blockinfile", "block")
        want = {"quorum": "quorum", True: "true", "true": "true", False: "false", "false": "false"}
        for value, expected in want.items():
            conf = yaml.safe_load(self.render(block, {**derived, "patroni_synchronous_mode": value}, loader))
            dcs = conf["bootstrap"]["dcs"]
            got = dcs["synchronous_mode"]
            self.assertEqual(str(got).lower(), expected, value)
            params = dcs["postgresql"]["parameters"]
            self.assertEqual("synchronous_commit" in params, expected != "false", value)
        # the example file ships the quorum default
        conf = yaml.safe_load(self.render(block, derived, loader))
        self.assertEqual(conf["bootstrap"]["dcs"]["synchronous_mode"], "quorum")
        self.assertEqual(conf["bootstrap"]["dcs"]["postgresql"]["parameters"]["tcp_keepalives_idle"], 30)

    def test_tls_reaches_postgresql_and_pgpool_together(self):
        """pg_ssl turns every PostgreSQL rule into hostssl, so Pgpool must speak TLS too and the server
        needs certificate files: found by the lab (bootstrap died with 'could not load server certificate
        file server.crt', then Pgpool with ssl=off was refused)."""
        loader = DataLoader()
        derived = derive(16)
        block = task_arg(loader, "03_Configure_Patroni.yml", "Create Patroni configuration file",
                         "ansible.builtin.blockinfile", "block")
        text = task_arg(loader, "04_Configure_Pgpool.yml", "Configure pgpool.conf", "copy", "content")
        certs = {"patroni_restapi_certfile": "/c/server.pem", "patroni_restapi_keyfile": "/c/server.key",
                 "patroni_restapi_cafile": "/c/ca.crt"}
        for on in (False, True):
            extra = {**derived, **certs, "pg_ssl": on}
            params = yaml.safe_load(self.render(block, extra, loader))["bootstrap"]["dcs"]["postgresql"]["parameters"]
            out = self.render(text, extra, loader)
            if on:
                self.assertEqual(params["ssl"], "on")
                self.assertEqual(params["ssl_cert_file"], "/c/server.pem")
                self.assertEqual(params["ssl_key_file"], "/c/server.key")
                self.assertEqual(params["ssl_ca_file"], "/c/ca.crt")
                self.assertRegex(out, r"(?m)^ssl = on")
                self.assertIn("ssl_cert = '/c/server.pem'", out)
            else:
                self.assertNotIn("ssl", params)
                self.assertRegex(out, r"(?m)^ssl = off")
                self.assertNotRegex(out, r"(?m)^ssl_cert")

    def test_patroni_has_no_trust_or_world_open_rules(self):
        _, conf = self.patroni(16)
        hba = conf["bootstrap"]["dcs"]["postgresql"]["pg_hba"] if "pg_hba" in conf["bootstrap"]["dcs"].get("postgresql", {}) \
            else conf["bootstrap"]["pg_hba"]
        for rule in hba:
            self.assertNotIn("trust", rule)
            self.assertNotIn("0.0.0.0/0", rule)

    def test_patroni_sets_scram_password_encryption(self):
        _, conf = self.patroni(16)
        params = conf["bootstrap"]["dcs"]["postgresql"]["parameters"]
        self.assertEqual(params["password_encryption"], "scram-sha-256")

    def pool_hba(self, extra=None):
        loader = DataLoader()
        plays = loader.load_from_file(os.path.join(REPO, "playbooks", "04_Configure_Pgpool.yml"))
        for play in plays:
            for task in play.get("tasks", []):
                if task.get("name") == "Create pool_hba.conf":
                    return self.render(task["ansible.builtin.copy"]["content"], extra or {}, loader)
        raise AssertionError("pool_hba task not found")

    def test_pool_hba_is_scram_only_and_subnet_scoped(self):
        out = self.pool_hba({"pgpool_client_subnets": ["10.20.0.0/16"]})
        rules = [ln.split() for ln in out.splitlines() if ln and not ln.startswith("#")]
        self.assertTrue(rules)
        for rule in rules:
            self.assertEqual(rule[-1], "scram-sha-256", rule)
        addresses = [r[3] for r in rules if r[0] == "host"]
        self.assertIn("192.168.122.0/24", addresses)
        self.assertIn("10.20.0.0/16", addresses)
        self.assertNotIn("0.0.0.0/0", addresses)

    def test_no_weak_auth_in_any_rendered_auth_file(self):
        _, conf = self.patroni(16)
        hba = conf["bootstrap"]["dcs"]["postgresql"].get("pg_hba") or conf["bootstrap"].get("pg_hba") or []
        self.assertTrue(hba, "pg_hba rules not found in the rendered patroni.yml")
        text = "\n".join(hba) + "\n" + self.pool_hba()
        for word in ("md5", "trust", "password ", "ident", "0.0.0.0/0"):
            self.assertNotIn(word, text)

    def test_pgpool_conf_matches_derived_values(self):
        loader = DataLoader()
        derived = derive(16)
        text = task_arg(loader, "04_Configure_Pgpool.yml", "Configure pgpool.conf", "copy", "content")
        out = self.render(text, derived, loader)
        pool = derived["pg_auto"]["pgpool"]
        found = dict(re.findall(r"^([a-z_0-9]+)\s*=\s*'?([^'\n#]*?)'?\s*(?:#.*)?$", out, re.MULTILINE))
        self.assertEqual(int(found["num_init_children"]), pool["num_init_children"])
        self.assertEqual(int(found["max_pool"]), pool["max_pool"])
        self.assertEqual(int(found["health_check_period"]), pool["health_check_period"])
        self.assertEqual(int(found["sr_check_period"]), pool["sr_check_period"])
        for i in range(3):
            self.assertIn("backend_hostname%d" % i, found)
        self.assertEqual(found["health_check_password"], "HCSECRET")
        self.assertEqual(found["sr_check_password"], "HCSECRET")

    def test_pgpool_is_only_a_pooler(self):
        # Patroni owns failover: pgpool runs nothing when a backend fails or the primary changes.
        loader = DataLoader()
        derived = derive(16)
        text = task_arg(loader, "04_Configure_Pgpool.yml", "Configure pgpool.conf", "copy", "content")
        out = self.render(text, derived, loader)
        found = dict(re.findall(r"^([a-z_0-9]+)\s*=\s*'?([^'\n#]*?)'?\s*(?:#.*)?$", out, re.MULTILINE))
        for key in ("failover_command", "failback_command", "follow_primary_command"):
            self.assertEqual(found.get(key), "", key)
        self.assertNotIn("follow_master_command", found)
        self.assertEqual(found["auto_failback"], "on")
        # idle pooled connections must expire (0 kept them forever and starved the new primary)
        self.assertGreater(int(found["connection_life_time"]), 0)
        # milliseconds: 10 marked a healthy standby with 30 ms of extra latency down (lab); default is 10000
        self.assertGreaterEqual(int(found["connect_timeout"]), 500)
        self.assertNotIn("wd_heartbeat_deadtime", found)
        self.assertEqual(found["detach_false_primary"], "off")
        self.assertEqual(found["failover_on_backend_error"], "off")
        self.assertEqual(int(found["search_primary_node_timeout"]),
                         derived["pg_auto"]["pgpool"]["search_primary_node_timeout"])
        # no online recovery either: pgpool must not run recovery scripts on PostgreSQL
        for key in found:
            self.assertFalse(key.startswith("recovery_") and found[key], key)

    def test_pgpool_scripts_never_change_postgresql(self):
        # Every script pgpool or its helpers run may read Patroni and call PCP, nothing more.
        forbidden = [r"\bpg_ctl\b", r"\bpg_promote\b", r"pg_rewind", r"pg_basebackup",
                     r"patronictl\s+(-\S+\s+\S+\s+)*(switchover|failover|restart|reinit|reload|pause|resume|edit-config|remove)",
                     r"pcp_promote_node\s+(\S+\s+)*-s\b", r"systemctl\s+(restart|stop|start)\s+(patroni|postgres)",
                     r"\bpsql\b"]
        sources = {}
        with open(os.path.join(REPO, "files", "pgpool_role_signal.sh")) as fh:
            sources["pgpool_role_signal.sh"] = fh.read()
        loader = DataLoader()
        sources["reattach_nodes.sh"] = task_arg(loader, "04_Configure_Pgpool.yml",
                                                "Deploy routing-role sync script", "copy", "content")
        for name, body in sources.items():
            code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
            for pattern in forbidden:
                self.assertIsNone(re.search(pattern, code), (name, pattern))
        names = [t.get("name") for p in loader.load_from_file(os.path.join(REPO, "playbooks", "04_Configure_Pgpool.yml"))
                 for t in p.get("tasks", [])]
        self.assertNotIn("Deploy failover script", names)
        self.assertNotIn("Deploy follow_master script", names)

    def test_pgbackrest_conf_uses_derived_process_max(self):
        loader = DataLoader()
        derived = derive(16)
        plays = loader.load_from_file(os.path.join(REPO, "playbooks", "05_Configure_Pgbackrest.yml"))
        text = None
        for task in plays[0]["tasks"]:
            if task.get("name") == "Create pgBackRest configuration file":
                text = task["copy"]["content"]
        self.assertIsNotNone(text)
        out = self.render(text, {**derived, "inventory_hostname": "bk", "repo_path": "/postgres/pgbackup",
                                 "stanza_name": "pgcluster"}, loader)
        want = derived["pg_auto"]["per_host"]["bk"]["pgbackrest_process_max"]
        self.assertIn("process-max=%d" % want, out)
        self.assertIn("repo1-retention-full=2", out)
        self.assertEqual(out.count("pg1-host="), 1)
        self.assertIn("pg3-host=", out)

    def test_kernel_sysctl_file(self):
        loader = DataLoader()
        derived = derive(16)
        tasks = loader.load_from_file(os.path.join(REPO, "roles", "pg_sizing", "tasks", "kernel.yml"))
        text = tasks[0]["ansible.builtin.copy"]["content"]
        out = self.render(text, derived, loader)
        kernel = derived["pg_auto"]["per_host"]["db1"]["kernel"]
        lines = [ln for ln in out.splitlines() if ln and not ln.startswith("#")]
        parsed = dict(ln.split(" = ") for ln in lines)
        self.assertEqual(set(parsed), set(kernel))
        for key, value in kernel.items():
            self.assertEqual(int(parsed[key]), value)

    def test_password_encryption_script_caches_and_refreshes(self):
        """Runs the shell from the 'Encrypt the pgpool passwords' task against a fake pg_enc:
        the first run encrypts, an identical second run reuses the cache, a changed password
        encrypts again, and the result file is private."""
        loader = DataLoader()
        plays = loader.load_from_file(os.path.join(REPO, "playbooks", "04_Configure_Pgpool.yml"))
        text = next(t["ansible.builtin.shell"] for pl in plays for t in pl.get("tasks", [])
                    if t.get("name", "").startswith("Encrypt the pgpool passwords"))
        with tempfile.TemporaryDirectory() as tmp:
            home, conf, bindir = (os.path.join(tmp, d) for d in ("home", "conf", "bin"))
            for d in (home, conf, bindir):
                os.mkdir(d)
            with open(os.path.join(home, ".pgpoolkey"), "w") as fh:
                fh.write("key\n")
            calls = os.path.join(tmp, "calls")
            fake = os.path.join(bindir, "pg_enc")
            with open(fake, "w") as fh:
                fh.write('#!/bin/sh\necho x >> "%s"\necho noise\nprintf "%%s" "$3" | base64\n' % calls)
            os.chmod(fake, 0o755)
            script = self.render(text, {"getent_passwd": {"postgres": ["", "", "", "", home]},
                                        "pgpool_conf_dir": conf}, loader)

            def run(**pw):
                env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"],
                           PW_ADMIN="a$b", PW_HC="hc", PW_PG="pg")
                env.update(pw)
                done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                return json.loads(done.stdout)

            def count():
                with open(calls) as fh:
                    return len(fh.read().split())

            first = run()
            self.assertTrue(first["admin"].startswith("AES") and first["pg"].startswith("AES"))
            self.assertEqual(count(), 3)
            self.assertEqual(run(), first)
            self.assertEqual(count(), 3)  # cache hit: pg_enc was not called again
            self.assertNotEqual(run(PW_HC="other")["hc"], first["hc"])
            self.assertEqual(count(), 6)
            mode = os.stat(os.path.join(conf, ".pgpool_secrets.json")).st_mode & 0o777
            self.assertEqual(mode, 0o600)


class StaticPlaybookChecks(unittest.TestCase):
    """Cheap text checks for mistakes the first lab run found by crashing."""

    def playbooks(self):
        d = os.path.join(REPO, "playbooks")
        for name in sorted(os.listdir(d)):
            if name.endswith(".yml"):
                with open(os.path.join(d, name)) as fh:
                    yield name, fh.read()

    def test_no_dotted_fact_names_used_as_dict_keys(self):
        # hostvars[x]['ansible_facts.fqdn'] is a key that does not exist; it must be ['ansible_facts']['fqdn']
        for name, text in self.playbooks():
            self.assertNotRegex(text, r"\[['\"]ansible_facts\.", name)

    def test_vip_commands_use_an_absolute_sudo_path(self):
        # pgpool 4.7 prefixes a bare first word with if_cmd_path and refuses to start without that file
        text = dict(self.playbooks())["04_Configure_Pgpool.yml"]
        for key in ("if_up_cmd", "if_down_cmd", "arping_cmd"):
            self.assertRegex(text, key + r" = '/usr/bin/sudo ")

    def test_pgpool_unit_does_not_restrict_the_capability_bounding_set(self):
        text = dict(self.playbooks())["04_Configure_Pgpool.yml"]
        self.assertNotRegex(text, r"(?m)^\s*CapabilityBoundingSet=")

    def test_patroni_playbook_defines_scope_before_using_it(self):
        text = dict(self.playbooks())["03_Configure_Patroni.yml"]
        self.assertRegex(text, r'(?m)^\s+scope: "\{\{ patroni_scope \}\}"')


if __name__ == "__main__":
    unittest.main()
