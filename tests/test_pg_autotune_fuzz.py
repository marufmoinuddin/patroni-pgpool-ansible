"""Randomised invariant tests for the calculator.

For many random clusters the calculator must either refuse (AutotuneError) or return
a configuration that satisfies the safety invariants. A seed is fixed so failures
reproduce; change SEED or ROUNDS to explore more.
"""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "filter_plugins"))
import pg_autotune as calc  # noqa: E402

SEED = 20261212
ROUNDS = 4000


def random_facts(rng):
    cores = rng.choice([1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128])
    ram = rng.choice([2048, 3650, 4096, 8192, 16384, 32768, 65536, 131072, 262144, 524288, 1048576])
    storage = rng.choice(["nvme", "ssd", "hdd", ""])
    wal = rng.choice([5, 10, 20, 50, 100, 500, 2000])
    # Mostly healthy clusters, with a minority of bad ones, so both outcomes are exercised.
    healthy = rng.random() < 0.8
    rtt = rng.choice([0.2, 1, 5, 19] if healthy else [25, 90, 150])
    skew = rng.choice([None, 0.5, 20] if healthy else [500])
    fsync = rng.choice([None, 0.1, 2, 10, 40] if healthy else [300])
    ntp = True if healthy else rng.random() > 0.5
    nodes = []
    for i in range(rng.choice([2, 3, 5])):
        nodes.append({
            "name": "db%d" % i, "cores": cores, "ram_mb": ram,
            "cgroup_cpu_max": "max 100000", "cgroup_mem_max": "max",
            "storage": storage, "wal_gb": wal, "wal_free_gb": wal,
            "data_free_gb": rng.choice([10, 50, 500]),
            "ntp_synced": ntp,
            "rtt_max_ms": rtt,
            "fsync_ms": fsync,
            "clock_skew_ms": skew,
        })
    return {
        "nodes": nodes,
        "pool_pairs": rng.choice([1, 2, 4, 8, 20, 100]),
        "pg_version": rng.choice([14, 15, 16, 17, 18, 19]),
    }


class Invariants(unittest.TestCase):
    def test_random_clusters(self):
        rng = random.Random(SEED)
        accepted = refused = 0
        for _ in range(ROUNDS):
            facts = random_facts(rng)
            try:
                out = calc.compute(facts)
            except calc.AutotuneError:
                refused += 1
                continue
            accepted += 1
            pg, pool, pat, etcd = out["postgresql"], out["pgpool"], out["patroni"], out["etcd"]
            mem = out["memory"]
            # connections: pgpool can never hold more server connections than PostgreSQL allows
            self.assertLessEqual(pool["num_init_children"] * pool["max_pool"],
                                 pg["max_connections"] - calc.SUPERUSER_RESERVE, facts)
            self.assertLessEqual(pool["num_init_children"] * pool["max_pool"], pool["server_budget"], facts)
            # memory: the worst case stays inside the limit and the buffers fit in RAM
            self.assertLessEqual(mem["worst_case_mb"], mem["worst_case_limit_mb"], facts)
            self.assertLess(pg["shared_buffers_mb"], mem["ram_mb"] * 0.26 + 1, facts)
            # patroni timing
            self.assertLessEqual(pat["loop_wait"] + 2 * pat["retry_timeout"], pat["ttl"], facts)
            # pgpool must not sit in its primary search for long (it blocks re-attach requests)
            self.assertTrue(0 < pool["search_primary_node_timeout"] <= 15, facts)
            # etcd timing
            self.assertEqual(etcd["election_timeout_ms"], 10 * etcd["heartbeat_interval_ms"], facts)
            self.assertTrue(100 <= etcd["heartbeat_interval_ms"] <= 500, facts)
            # basic ranges
            self.assertTrue(4 <= pg["work_mem_mb"] <= 256, facts)
            self.assertGreaterEqual(pg["max_worker_processes"], pg["max_parallel_workers"], facts)
            self.assertGreater(pg["max_wal_size_gb"], pg["min_wal_size_gb"] - 1, facts)
            for host in out["per_host"].values():
                self.assertGreaterEqual(host["pgbackrest_process_max"], 2, facts)
            # determinism
            self.assertEqual(out, calc.compute(facts))
        # the generator must exercise both outcomes or the test proves nothing
        self.assertGreater(accepted, ROUNDS // 20, (accepted, refused))
        self.assertGreater(refused, ROUNDS // 20, (accepted, refused))


if __name__ == "__main__":
    unittest.main()
