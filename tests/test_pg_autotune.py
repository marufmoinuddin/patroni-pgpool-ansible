"""Unit tests for the pg_autotune calculator (no cluster, no Ansible).

Run from the repository root:
    python3 -m unittest discover -s tests -p 'test_*.py' -v
"""
import importlib.util
import pathlib
import unittest

MODULE = pathlib.Path(__file__).resolve().parent.parent / "filter_plugins" / "pg_autotune.py"
spec = importlib.util.spec_from_file_location("pg_autotune", MODULE)
calc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(calc)


def node(name, cores=8, ram=32768, **extra):
    base = {
        "name": name,
        "cores": cores,
        "ram_mb": ram,
        "cgroup_cpu_max": "max 100000",
        "cgroup_mem_max": "max",
        "storage": "nvme",
        "wal_gb": 800,
        "wal_free_gb": 560,
        "data_free_gb": 300,
        "ntp_synced": True,
        "rtt_max_ms": 0.4,
    }
    base.update(extra)
    return base


def cluster(cores=8, ram=32768, **extra):
    return {"nodes": [node("db%d" % i, cores, ram, **extra) for i in (1, 2, 3)]}


class WorkedExamples(unittest.TestCase):
    def test_eight_cores_32gb(self):
        out = calc.compute(cluster(8, 32768))
        self.assertEqual(out["connections"]["budget"], 200)
        self.assertEqual(out["postgresql"]["max_connections"], 230)
        self.assertEqual(out["pgpool"]["num_init_children"], 40)
        self.assertEqual(out["postgresql"]["work_mem_mb"], 68)
        self.assertEqual(out["postgresql"]["shared_buffers_mb"], 8192)
        self.assertEqual(out["per_host"]["db1"]["kernel"]["vm.nr_hugepages"], 4775)

    def test_sixty_four_cores_256gb(self):
        out = calc.compute(cluster(64, 262144))
        self.assertEqual(out["connections"]["budget"], 640)
        self.assertEqual(out["postgresql"]["max_connections"], 670)
        self.assertEqual(out["pgpool"]["num_init_children"], 128)
        self.assertEqual(out["postgresql"]["work_mem_mb"], 68)
        self.assertEqual(out["pgpool"]["listen_backlog_multiplier"], 4)

    def test_work_mem_is_not_reduced_by_pgpool_demand(self):
        # Old formula divided by the whole pool; the new one must not move with pgpool demand.
        small = calc.compute(cluster(8, 32768), {})
        big = calc.compute(cluster(8, 32768), {"pgpool.num_init_children": 40})
        self.assertEqual(small["postgresql"]["work_mem_mb"], big["postgresql"]["work_mem_mb"])


class SmallHost(unittest.TestCase):
    def test_four_gb_vm_is_accepted_and_stays_inside_the_memory_limit(self):
        # A "4 GB" VM reports about 3650 MB. Found in the first lab run: the old floor refused it,
        # and then the worst-case check did, because the connection floor is fixed.
        out = calc.compute(cluster(4, 3650))
        mem = out["memory"]
        self.assertLessEqual(mem["worst_case_mb"], mem["worst_case_limit_mb"])
        self.assertGreaterEqual(out["postgresql"]["work_mem_mb"], 4)
        self.assertGreaterEqual(out["postgresql"]["maintenance_work_mem_mb"], 64)

    def test_below_the_floor_is_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "minimum is"):
            calc.compute(cluster(4, 3000))


class Patroni(unittest.TestCase):
    def test_lan_profile(self):
        out = calc.compute(cluster())
        self.assertEqual((out["patroni"]["ttl"], out["patroni"]["loop_wait"], out["patroni"]["retry_timeout"]), (20, 5, 5))
        self.assertEqual(out["pgpool"]["health_check_period"], 5)
        self.assertEqual(out["pgpool"]["sr_check_period"], 3)
        # short on purpose: pgpool's main process cannot re-attach anything while it searches
        self.assertEqual(out["pgpool"]["search_primary_node_timeout"], 10)

    def test_regional_profile(self):
        out = calc.compute(cluster(rtt_max_ms=50.0))
        self.assertEqual((out["patroni"]["ttl"], out["patroni"]["loop_wait"], out["patroni"]["retry_timeout"]), (30, 5, 10))
        self.assertEqual(out["patroni"]["profile"], "regional")

    def test_rtt_above_limit_is_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "exceeds 100 ms"):
            calc.compute(cluster(rtt_max_ms=150.0))

    def test_override_that_breaks_patroni_constraint_is_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "loop_wait"):
            calc.compute(cluster(), {"patroni.ttl": 8})


class Etcd(unittest.TestCase):
    def test_heartbeat_follows_rtt(self):
        out = calc.compute(cluster(rtt_max_ms=0.4))
        self.assertEqual(out["etcd"]["heartbeat_interval_ms"], 100)
        self.assertEqual(out["etcd"]["election_timeout_ms"], 1000)

    def test_heartbeat_exceeds_fsync(self):
        facts = cluster()
        facts["nodes"][0]["fsync_ms"] = 80.0
        out = calc.compute(facts)
        self.assertEqual(out["inputs"]["fsync_ms"], 80.0)
        self.assertEqual(out["etcd"]["heartbeat_interval_ms"], 160)  # 2 x fsync > RTT
        self.assertEqual(out["etcd"]["election_timeout_ms"], 1600)

    def test_witness_rtt_and_fsync_count_but_not_hardware(self):
        facts = cluster()
        facts["witness_nodes"] = [node("etcd1", cores=2, ram=4096, rtt_max_ms=60.0, fsync_ms=30.0)]
        out = calc.compute(facts)
        self.assertEqual(out["inputs"]["rtt_p99_ms"], 60.0)
        self.assertEqual(out["patroni"]["profile"], "regional")
        self.assertEqual(out["inputs"]["cores"], 8)  # the 2-core witness did not shrink the cluster
        self.assertEqual(out["inputs"]["nodes"], ["db1", "db2", "db3"])


class Preflight(unittest.TestCase):
    def test_mixed_hardware_refused(self):
        facts = {"nodes": [node("a", 8, 32768), node("b", 16, 32768)]}
        with self.assertRaisesRegex(calc.AutotuneError, "differ by more than 10%"):
            calc.compute(facts)

    def test_ntp_not_synced_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "NTP-synchronised"):
            calc.compute(cluster(ntp_synced=False))

    def test_clock_skew_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "clock skew"):
            calc.compute(cluster(clock_skew_ms=250.0))

    def test_clock_skew_within_limit_accepted(self):
        out = calc.compute(cluster(clock_skew_ms=-3.0))
        self.assertEqual(out["formula_version"], calc.FORMULA_VERSION)

    def test_too_few_cores_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "minimum is 2"):
            calc.compute({"nodes": [node("x", cores=1, ram=8192)]})

    def test_low_data_space_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "data volume"):
            calc.compute(cluster(data_free_gb=5))

    def test_no_rtt_and_no_override_refused(self):
        facts = cluster()
        for n in facts["nodes"]:
            n["rtt_max_ms"] = None
        with self.assertRaisesRegex(calc.AutotuneError, "no node-to-node RTT"):
            calc.compute(facts)
        out = calc.compute(facts, {"rtt_p99_ms": 0.5})
        self.assertEqual(out["inputs"]["rtt_source"], "override")

    def test_no_nodes_refused(self):
        with self.assertRaises(calc.AutotuneError):
            calc.compute({"nodes": []})


class Facts(unittest.TestCase):
    def test_cgroup_cpu_quota_caps_cores(self):
        facts = {"nodes": [node("db%d" % i, cores=16, ram=32768, cgroup_cpu_max="400000 100000") for i in (1, 2, 3)]}
        out = calc.compute(facts)
        self.assertEqual(out["inputs"]["cores"], 4)

    def test_cgroup_memory_caps_ram(self):
        limit = 16 * 1024 * 1024 * 1024  # 16 GiB in bytes
        facts = {"nodes": [node("db%d" % i, cores=8, ram=32768, cgroup_mem_max=str(limit)) for i in (1, 2, 3)]}
        out = calc.compute(facts)
        self.assertEqual(out["inputs"]["ram_mb"], 16384)

    def test_unknown_storage_is_assumed_ssd_and_noted(self):
        facts = cluster(storage="")
        out = calc.compute(facts)
        self.assertEqual(out["postgresql"]["random_page_cost"], 1.1)
        self.assertEqual(out["postgresql"]["effective_io_concurrency"], 100)
        self.assertTrue(any("assumed ssd" in note for note in out["inputs"]["notes"]))

    def test_hdd_is_the_cluster_storage_when_any_node_is_hdd(self):
        facts = cluster()
        facts["nodes"][1]["storage"] = "hdd"
        out = calc.compute(facts)
        self.assertEqual(out["postgresql"]["random_page_cost"], 4.0)
        self.assertEqual(out["postgresql"]["effective_io_concurrency"], 2)

    def test_backup_node_gets_per_host_values_only(self):
        facts = cluster()
        facts["backup_nodes"] = [node("bk", cores=8, ram=16384)]
        out = calc.compute(facts)
        self.assertEqual(out["per_host"]["bk"]["pgbackrest_process_max"], 2)
        self.assertEqual(out["inputs"]["nodes"], ["db1", "db2", "db3"])
        self.assertEqual(out["inputs"]["ram_mb"], 32768)

    def test_pool_pairs_drive_pgpool(self):
        facts = cluster()
        facts["pool_pairs"] = 2
        out = calc.compute(facts)
        self.assertEqual(out["pgpool"]["max_pool"], 2)
        self.assertEqual(out["pgpool"]["num_init_children"], 80)

    def test_raw_facts_are_kept_for_recompute(self):
        facts = cluster()
        out = calc.compute(facts)
        self.assertEqual(out["inputs"]["facts"]["nodes"][0]["name"], "db1")


class Overrides(unittest.TestCase):
    def test_override_is_recorded(self):
        out = calc.compute(cluster(), {"postgresql.work_mem_mb": 16})
        self.assertEqual(out["postgresql"]["work_mem_mb"], 16)
        self.assertEqual(out["inputs"]["overrides"], {"postgresql.work_mem_mb": 16})

    def test_unknown_override_key_is_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "does not name a computed value"):
            calc.compute(cluster(), {"postgresql.no_such_key": 1})

    def test_override_that_exhausts_memory_is_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "worst-case memory"):
            calc.compute(cluster(), {"postgresql.work_mem_mb": 256, "postgresql.autovacuum_max_workers": 10,
                                     "postgresql.maintenance_work_mem_mb": 2048})

    def test_pgpool_override_above_connection_budget_is_refused(self):
        with self.assertRaisesRegex(calc.AutotuneError, "pgpool worst-case demand"):
            calc.compute(cluster(), {"pgpool.num_init_children": 500})


class PostgresVersions(unittest.TestCase):
    def facts(self, version):
        f = cluster()
        f["pg_version"] = version
        return f

    def test_default_is_16_and_has_no_extras(self):
        out = calc.compute(cluster())
        self.assertEqual(out["inputs"]["pg_version"], 16)
        self.assertEqual(out["postgresql_extra"], {})

    def test_core_values_do_not_depend_on_version(self):
        base = calc.compute(self.facts(16))["postgresql"]
        for v in (14, 15, 17, 18, 19):
            self.assertEqual(calc.compute(self.facts(v))["postgresql"], base, v)

    def test_text_forms_are_accepted(self):
        for text in ("17", "17.2", "PostgreSQL 17"):
            self.assertEqual(calc.compute(self.facts(text))["inputs"]["pg_version"], 17)

    def test_io_workers_only_from_18(self):
        self.assertEqual(calc.compute(self.facts(17))["postgresql_extra"], {})
        out = calc.compute(self.facts(18))
        self.assertEqual(out["postgresql_extra"], {"io_workers": 3})  # 8 cores // 4 = 2, floor 3
        big = cluster(cores=64, ram=262144)
        big["pg_version"] = 18
        self.assertEqual(calc.compute(big)["postgresql_extra"]["io_workers"], 16)

    def test_unverified_newest_version_is_accepted_with_a_note(self):
        out = calc.compute(self.facts(19))
        self.assertTrue(any("19" in n and "release" in n for n in out["inputs"]["notes"]))
        self.assertFalse(any("newer than" in n for n in calc.compute(self.facts(18))["inputs"]["notes"]))

    def test_out_of_range_refused(self):
        for v in (13, 20, "abc"):
            with self.assertRaises(calc.AutotuneError):
                calc.compute(self.facts(v))


class Robustness(unittest.TestCase):
    def test_witness_needs_only_timing_facts(self):
        facts = cluster()
        facts["witness_nodes"] = [{"name": "e1", "rtt_max_ms": 1.0, "fsync_ms": 30.0}]
        out = calc.compute(facts)
        self.assertEqual(out["etcd"]["heartbeat_interval_ms"], 100)  # 2 x 30 ms < 100 floor

    def test_witness_clock_skew_refused(self):
        facts = cluster()
        facts["witness_nodes"] = [{"name": "e1", "rtt_max_ms": 1.0, "clock_skew_ms": 400}]
        with self.assertRaisesRegex(calc.AutotuneError, "clock skew"):
            calc.compute(facts)

    def test_missing_fact_is_a_refusal_not_a_traceback(self):
        facts = cluster()
        del facts["nodes"][0]["cores"]
        with self.assertRaisesRegex(calc.AutotuneError, "missing a required fact"):
            calc.compute(facts)

    def test_witness_without_name_refused(self):
        facts = cluster()
        facts["witness_nodes"] = [{"rtt_max_ms": 1.0}]
        with self.assertRaisesRegex(calc.AutotuneError, "no name"):
            calc.compute(facts)


class Jit(unittest.TestCase):
    def test_jit_is_off_on_every_size_and_can_be_overridden(self):
        for cores, ram in ((4, 8192), (16, 65536), (64, 262144)):
            self.assertEqual(calc.compute(cluster(cores, ram))["postgresql"]["jit"], "off")
        out = calc.compute(cluster(), {"postgresql.jit": "on"})
        self.assertEqual(out["postgresql"]["jit"], "on")


if __name__ == "__main__":
    unittest.main()
