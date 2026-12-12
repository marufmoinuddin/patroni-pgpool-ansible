"""pg_autotune: derive PostgreSQL, Patroni, etcd, pgpool-II and kernel settings
from measured host facts.

This module is a pure function: no I/O, no Ansible state. The same facts always
produce the same output. It is used in two places:

  * Ansible, as the ``pg_autotune`` filter (playbooks/00_Autotune.yml)
  * by hand, through tools/pg_autotune.py (docs/deployment/manual.md)

The formulas are the constants and functions below, summarised in README.md
("Auto-tuning"). Constants marked "estimate" are unverified until the lab run; they are kept as
module constants so a change is one line and is recorded in FORMULA_VERSION.
"""
from __future__ import annotations

import math

FORMULA_VERSION = "1.2.2"

# PostgreSQL major versions. Every parameter in the core set below exists with the
# same meaning in all of 14..19. SUPPORTED_MAX is the newest major the calculator
# accepts; VERIFIED_MAX is the newest whose parameter changes were checked when this
# was written. Between them the core set is used unchanged and a note says so.
SUPPORTED_MIN = 14
VERIFIED_MAX = 18
SUPPORTED_MAX = 19
DEFAULT_PG_VERSION = 16

# Storage class -> (random_page_cost, effective_io_concurrency)
STORAGE_PARAMS = {"nvme": (1.1, 200), "ssd": (1.1, 100), "hdd": (4.0, 2)}
STORAGE_RANK = {"nvme": 0, "ssd": 1, "hdd": 2}  # higher = less capable

MIN_CORES = 2
# A "4 GB" VM reports about 3.6-3.9 GB usable, so the floor sits just below that.
MIN_RAM_MB = 3584
MIN_DATA_FREE_GB = 20
MIN_WAL_FREE_GB = 10
HOMOGENEITY_RATIO = 1.10       # largest node may exceed the smallest by 10%
MAX_RTT_MS = 100.0             # above this the failover window cannot be honoured
MAX_CLOCK_SKEW_MS = 100.0      # chrony offset above this breaks lease timing (estimate)
HEARTBEAT_MIN_MS = 100
HEARTBEAT_MAX_MS = 500

OS_RESERVE_FLOOR_MB = 1024
OS_RESERVE_PCT = 0.10
STACK_RESERVE_MB = 512         # etcd + Patroni + pgpool processes (estimate)
SHARED_BUFFERS_PCT = 0.25
SHARED_BUFFERS_CAP_MB = 65536
CONN_RESIDENT_MB = 10          # resident cost per idle backend (estimate)
IDLE_MEMORY_SHARE = 0.5        # share of the backend budget idle connections may use
CONN_FLOOR_MIN = 100
CONN_FLOOR_PER_CORE = 3
CONN_CEILING_MIN = 200
CONN_CEILING_PER_CORE = 10     # PostgreSQL degrades past this (estimate)
SUPERUSER_RESERVE = 30         # superuser, replication and Patroni headroom
POOL_HEADROOM = 0.8            # share of the server budget pgpool may hold
MEMORY_LIMIT_PCT = 0.8         # worst-case budget must stay under this share of RAM
WORK_MEM_SHARE = 0.2
# JIT compilation adds tens of milliseconds to a query's first run and can make latency
# spikes worse under a pooled OLTP workload, so it is off. Analytics clusters can set
# autotune_overrides: {postgresql.jit: "on"}.
JIT = "off"
# How long pgpool's main process searches for a primary after it detaches one. While it
# searches it handles no other failover or attach request, so a long value delays the
# re-attach of a primary that Patroni restarted in place (lab run 2026-12-12: 60 s gave a
# 60 s outage). Patroni's election does not need pgpool to wait: the on_role_change
# callback tells pgpool which node won, and the 5 s timer repairs a missed callback.
SEARCH_PRIMARY_TIMEOUT_S = 10
DEFAULT_POOL_PAIRS = 4         # until discovery counts databases (see 08 report)

# Patroni profiles keyed by the measured RTT (ms, p99 proxy)
PATRONI_PROFILES = [
    (20.0, ("lan", 20, 5, 5)),
    (MAX_RTT_MS, ("regional", 30, 5, 10)),
]


class AutotuneError(ValueError):
    """Refusal: the facts or the computed result are unsafe. The message names the cause."""


def _clamp(value, low, high):
    return max(low, min(high, value))


def _as_bool(value):
    """Ansible may hand over template output as text; bool('False') is True, so parse it."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "on")
    return bool(value)


def _pg_major(value):
    """Major version as an int. Accepts 16, '16', '16.4' or 'PostgreSQL 16'."""
    text = str(DEFAULT_PG_VERSION if value in (None, "") else value)
    digits = "".join(ch if ch.isdigit() else " " for ch in text).split()
    if not digits:
        raise AutotuneError(f"pg_version {value!r} is not a version number")
    major = int(digits[0])
    if not SUPPORTED_MIN <= major <= SUPPORTED_MAX:
        raise AutotuneError(
            f"PostgreSQL {major} is outside the supported range {SUPPORTED_MIN}..{SUPPORTED_MAX}"
        )
    return major


def _version_extras(pg_version, cores):
    """Settings that exist only in some majors. Kept apart from the core set so a
    version that lacks one never receives it (an unknown parameter stops PostgreSQL)."""
    extra = {}
    if pg_version >= 18:
        # Asynchronous I/O (io_method=worker is the default): size the worker pool with cores.
        extra["io_workers"] = int(_clamp(cores // 4, 3, 32))
    return extra


def _cgroup_cores(cpu_max):
    """cgroup v2 cpu.max: 'max 100000' (no limit) or '<quota> <period>'."""
    parts = str(cpu_max or "max").split()
    if len(parts) != 2 or parts[0] == "max":
        return None
    return int(parts[0]) / int(parts[1])


def _cgroup_mem_mb(mem_max):
    """cgroup v2 memory.max: 'max' (no limit) or a byte count."""
    text = str(mem_max or "max").strip()
    if not text.isdigit():
        return None
    return int(text) // (1024 * 1024)


def _effective_witness(node):
    """An etcd-only host: only its network and disk timing matter (no cores, RAM or WAL)."""
    try:
        name = str(node["name"])
    except (KeyError, TypeError):
        raise AutotuneError("a witness_nodes entry has no name") from None
    rtt, fsync, skew = node.get("rtt_max_ms"), node.get("fsync_ms"), node.get("clock_skew_ms")
    return {
        "name": name,
        "rtt_max_ms": None if rtt in (None, "") else float(rtt),
        "fsync_ms": None if fsync in (None, "") else float(fsync),
        "clock_skew_ms": None if skew in (None, "") else abs(float(skew)),
        "notes": [],
    }


def _effective_node(node):
    try:
        return _effective_node_unchecked(node)
    except (KeyError, TypeError) as exc:
        raise AutotuneError(
            f"node {node.get('name', '?') if isinstance(node, dict) else node!r} is missing a required fact: {exc}"
        ) from None


def _effective_node_unchecked(node):
    name = str(node["name"])
    cores = int(node["cores"])
    ram = int(node["ram_mb"])
    quota = _cgroup_cores(node.get("cgroup_cpu_max"))
    if quota is not None:
        cores = min(cores, max(1, int(quota)))
    limit = _cgroup_mem_mb(node.get("cgroup_mem_max"))
    if limit is not None:
        ram = min(ram, limit)
    storage = str(node.get("storage") or "").strip().lower()
    notes = []
    if storage not in STORAGE_PARAMS:
        notes.append(f"unknown storage class {storage!r} on {name}; assumed ssd")
        storage = "ssd"
    rtt = node.get("rtt_max_ms")
    fsync = node.get("fsync_ms")
    skew = node.get("clock_skew_ms")
    if skew in ("", None):
        skew = None
    return {
        "fsync_ms": None if fsync in (None, "") else float(fsync),
        "clock_skew_ms": None if skew is None else abs(float(skew)),
        "name": name,
        "cores": cores,
        "ram_mb": ram,
        "storage": storage,
        "wal_gb": float(node["wal_gb"]),
        "wal_free_gb": float(node["wal_free_gb"]),
        "data_free_gb": float(node["data_free_gb"]),
        "ntp_synced": _as_bool(node["ntp_synced"]),
        "rtt_max_ms": None if rtt in (None, "") else float(rtt),
        "notes": notes,
    }


def _preflight(nodes):
    """Section 5.0: stop the run rather than write a risky configuration."""
    for n in nodes:
        if n["cores"] < MIN_CORES:
            raise AutotuneError(f"{n['name']}: {n['cores']} usable cores; minimum is {MIN_CORES}")
        if n["ram_mb"] < MIN_RAM_MB:
            raise AutotuneError(f"{n['name']}: {n['ram_mb']} MB usable RAM; minimum is {MIN_RAM_MB}")
        if n["data_free_gb"] < MIN_DATA_FREE_GB:
            raise AutotuneError(f"{n['name']}: {n['data_free_gb']:.1f} GB free on the data volume; minimum is {MIN_DATA_FREE_GB}")
        if n["wal_free_gb"] < MIN_WAL_FREE_GB:
            raise AutotuneError(f"{n['name']}: {n['wal_free_gb']:.1f} GB free on the WAL volume; minimum is {MIN_WAL_FREE_GB}")
        if not n["ntp_synced"]:
            raise AutotuneError(f"{n['name']}: clock is not NTP-synchronised; fix chrony/timesyncd first")
        if n["clock_skew_ms"] is not None and n["clock_skew_ms"] > MAX_CLOCK_SKEW_MS:
            raise AutotuneError(f"{n['name']}: clock skew {n['clock_skew_ms']:.1f} ms exceeds {MAX_CLOCK_SKEW_MS:.0f} ms")
    cores = [n["cores"] for n in nodes]
    rams = [n["ram_mb"] for n in nodes]
    if max(cores) > min(cores) * HOMOGENEITY_RATIO or max(rams) > min(rams) * HOMOGENEITY_RATIO:
        raise AutotuneError(
            "DB nodes differ by more than 10% in cores or RAM. Cluster-wide values use "
            "the smallest node, so a mixed tier overcommits the small ones. Make the tier "
            "homogeneous or set the effective limits per host (cgroup)."
        )


def _set_path(tree, dotted, value):
    node = tree
    parts = dotted.split(".")
    for part in parts[:-1]:
        if part not in node or not isinstance(node[part], dict):
            raise AutotuneError(f"override {dotted!r} does not name a computed value")
        node = node[part]
    if parts[-1] not in node:
        raise AutotuneError(f"override {dotted!r} does not name a computed value")
    node[parts[-1]] = value


def _check_invariants(out):
    pg = out["postgresql"]
    pool = out["pgpool"]
    conn = out["connections"]
    pat = out["patroni"]
    if pat["loop_wait"] + 2 * pat["retry_timeout"] > pat["ttl"]:
        raise AutotuneError("Patroni overrides violate loop_wait + 2 x retry_timeout <= ttl")
    if pool["num_init_children"] * pool["max_pool"] > pool["server_budget"]:
        raise AutotuneError("pgpool worst-case demand exceeds its server budget")
    if pool["server_budget"] >= conn["budget"]:
        raise AutotuneError("pgpool server budget must stay below the connection budget")
    if pool["num_init_children"] * pool["max_pool"] > pg["max_connections"] - SUPERUSER_RESERVE:
        raise AutotuneError(
            f"pgpool worst case ({pool['num_init_children']} x {pool['max_pool']}) exceeds "
            f"max_connections ({pg['max_connections']}) minus the {SUPERUSER_RESERVE}-connection reserve"
        )
    active = 3 * out["inputs"]["cores"]
    total = (
        pg["shared_buffers_mb"]
        + active * 3 * pg["work_mem_mb"]
        + pg["autovacuum_max_workers"] * pg["maintenance_work_mem_mb"]
        + conn["budget"] * CONN_RESIDENT_MB
    )
    limit = out["memory"]["ram_mb"] * MEMORY_LIMIT_PCT
    out["memory"]["worst_case_mb"] = int(total)
    out["memory"]["worst_case_limit_mb"] = int(limit)
    if total > limit:
        raise AutotuneError(
            f"worst-case memory ({int(total)} MB) exceeds {int(MEMORY_LIMIT_PCT * 100)}% of RAM "
            f"({int(limit)} MB); lower the override that raised it"
        )


def compute(facts, overrides=None):
    """facts: {"nodes": [...], "pg_version": optional major (default 16), "pool_pairs": optional int}
    overrides: {dotted.key: value}, applied last and recorded in the output."""
    overrides = dict(overrides or {})
    raw_nodes = facts.get("nodes") or []
    if not raw_nodes:
        raise AutotuneError("no DB nodes supplied to the calculator")
    nodes = [_effective_node(n) for n in raw_nodes]
    witnesses = [_effective_witness(n) for n in (facts.get("witness_nodes") or [])]
    notes = [note for n in nodes + witnesses for note in n["notes"]]
    _preflight(nodes)
    for w in witnesses:
        if w["clock_skew_ms"] is not None and w["clock_skew_ms"] > MAX_CLOCK_SKEW_MS:
            raise AutotuneError(f"{w['name']}: clock skew {w['clock_skew_ms']:.1f} ms exceeds {MAX_CLOCK_SKEW_MS:.0f} ms")

    # RTT and fsync are cluster-wide limits: they include the witness (etcd) hosts,
    # but witnesses never set cores, RAM or WAL sizes.
    measured = [n["rtt_max_ms"] for n in nodes + witnesses if n["rtt_max_ms"] is not None]
    if "rtt_p99_ms" in overrides:
        rtt = float(overrides.pop("rtt_p99_ms"))
        rtt_source = "override"
    elif measured:
        rtt = max(measured)
        rtt_source = "measured"
    else:
        raise AutotuneError(
            "no node-to-node RTT could be measured (ICMP blocked?). Allow ping between DB nodes "
            "or set autotune_overrides: {rtt_p99_ms: <ms>}"
        )
    if rtt > MAX_RTT_MS:
        raise AutotuneError(f"RTT p99 {rtt:.1f} ms exceeds {MAX_RTT_MS:.0f} ms; the failover window cannot be honoured")

    cores = min(n["cores"] for n in nodes)
    ram = min(n["ram_mb"] for n in nodes)
    wal_gb = min(n["wal_gb"] for n in nodes)
    storage = max((n["storage"] for n in nodes), key=lambda s: STORAGE_RANK[s])
    pg_version = _pg_major(facts.get("pg_version"))
    if pg_version > VERIFIED_MAX:
        notes.append(
            f"PostgreSQL {pg_version} is newer than the newest version this calculator was checked "
            f"against ({VERIFIED_MAX}). The core parameter set is used; review the {pg_version} release "
            "notes for renamed or removed settings before bootstrap."
        )
    pool_pairs = int(facts.get("pool_pairs") or DEFAULT_POOL_PAIRS)
    if pool_pairs < 1:
        raise AutotuneError("pool_pairs must be at least 1")

    # 5.1 memory budget
    r_os = max(OS_RESERVE_FLOOR_MB, int(OS_RESERVE_PCT * ram))
    sb = int(min(SHARED_BUFFERS_PCT * ram, SHARED_BUFFERS_CAP_MB))
    backend_budget = ram - r_os - STACK_RESERVE_MB - sb
    if backend_budget < 1024:
        raise AutotuneError(f"only {backend_budget} MB left for backends after shared_buffers and OS reserve; the host is too small")

    # 5.2 connection budget
    n_mem = int(IDLE_MEMORY_SHARE * backend_budget / CONN_RESIDENT_MB)
    n_floor = max(CONN_FLOOR_MIN, CONN_FLOOR_PER_CORE * cores)
    n_ceiling = max(CONN_CEILING_MIN, CONN_CEILING_PER_CORE * cores)
    budget = int(_clamp(n_mem, n_floor, n_ceiling))
    max_connections = budget + SUPERUSER_RESERVE

    # 5.3 PostgreSQL
    active = 3 * cores
    work_mem = int(_clamp(int((ram - sb) * WORK_MEM_SHARE / (3 * active)), 4, 256))
    maint = int(_clamp(int(0.05 * ram), 64, 2048))
    rpc, eic = STORAGE_PARAMS[storage]
    # On a small host the two per-process allowances can push the worst case over the
    # memory limit (the connection floor is fixed). Shrink them, never below their
    # minimums, before the invariant check would refuse the host.
    workers = int(_clamp(cores // 4, 3, 10))
    limit_mb = ram * MEMORY_LIMIT_PCT
    fixed = sb + budget * CONN_RESIDENT_MB
    while work_mem > 4 or maint > 64:
        if fixed + active * 3 * work_mem + workers * maint <= limit_mb:
            break
        work_mem = max(4, int(work_mem * 0.8))
        maint = max(64, int(maint * 0.8))
    max_wal = int(_clamp(int(0.25 * wal_gb), 4, 64))
    min_wal = max(1, max_wal // 4)
    jit = JIT

    # 5.4 pgpool-II
    server_budget = int(POOL_HEADROOM * budget)
    children = int(_clamp(server_budget // pool_pairs, 16, 1024))
    backlog = 4 if children >= 128 else 2

    # 5.5 Patroni and etcd
    for limit, (profile, ttl, loop, retry) in PATRONI_PROFILES:
        if rtt <= limit:
            break
    if loop + 2 * retry > ttl:
        raise AutotuneError("Patroni profile violates loop_wait + 2 x retry_timeout <= ttl")
    fsync_vals = [n["fsync_ms"] for n in nodes + witnesses if n["fsync_ms"] is not None]
    fsync_ms = max(fsync_vals) if fsync_vals else None
    # etcd needs the heartbeat to exceed both the network RTT and a WAL fsync.
    heartbeat_basis = max(rtt, 2 * fsync_ms) if fsync_ms is not None else rtt
    heartbeat = int(_clamp(round(heartbeat_basis), HEARTBEAT_MIN_MS, HEARTBEAT_MAX_MS))

    out = {
        "formula_version": FORMULA_VERSION,
        "inputs": {
            "cores": cores,
            "ram_mb": ram,
            "wal_gb": int(wal_gb),
            "storage": storage,
            "rtt_p99_ms": rtt,
            "rtt_source": rtt_source,
            "fsync_ms": fsync_ms,
            "pool_pairs": pool_pairs,
            "pg_version": pg_version,
            "nodes": [n["name"] for n in nodes],
            "overrides": {},
            "notes": notes,
            # Raw facts are kept so playbook 04 can recompute pgpool when the live
            # database count differs from the value used at setup (see 04_Configure_Pgpool.yml).
            "facts": facts,
        },
        "memory": {
            "ram_mb": ram,
            "reserve_os_mb": r_os,
            "reserve_stack_mb": STACK_RESERVE_MB,
            "shared_buffers_mb": sb,
            "backend_budget_mb": backend_budget,
        },
        "connections": {
            "budget": budget,
            "idle_memory_limit": n_mem,
            "floor": n_floor,
            "ceiling": n_ceiling,
        },
        "postgresql": {
            "max_connections": max_connections,
            "shared_buffers_mb": sb,
            "effective_cache_size_mb": int(0.65 * ram),
            "maintenance_work_mem_mb": maint,
            "wal_buffers_mb": int(_clamp(int(0.02 * sb), 16, 64)),
            "work_mem_mb": work_mem,
            "max_worker_processes": max(cores + 4, 8),
            "max_parallel_workers": max(cores // 2, 2),
            "max_parallel_workers_per_gather": int(_clamp(cores // 8, 1, 4)),
            "max_parallel_maintenance_workers": int(_clamp(cores // 4, 2, 8)),
            "autovacuum_max_workers": workers,
            "random_page_cost": rpc,
            "effective_io_concurrency": eic,
            "max_wal_size_gb": max_wal,
            "min_wal_size_gb": min_wal,
            "max_slot_wal_keep_size_gb": int(0.4 * wal_gb),
            "checkpoint_completion_target": 0.9,
            "jit": jit,
        },
        "postgresql_extra": _version_extras(pg_version, cores),
        "pgpool": {
            "max_pool": pool_pairs,
            "server_budget": server_budget,
            "num_init_children": children,
            "reserved_connections": 2,
            "listen_backlog_multiplier": backlog,
            "health_check_period": ttl // 4,
            "sr_check_period": max(3, loop // 2),
            "search_primary_node_timeout": SEARCH_PRIMARY_TIMEOUT_S,
        },
        "patroni": {
            "profile": profile,
            "ttl": ttl,
            "loop_wait": loop,
            "retry_timeout": retry,
        },
        "etcd": {
            "heartbeat_interval_ms": heartbeat,
            "election_timeout_ms": 10 * heartbeat,
        },
        "per_host": {},
    }

    # 5.6 kernel (hugepages follow the cluster shared_buffers; writeback follows each host's RAM)
    hugepages = int(math.ceil(sb * 1.15 / 2)) + 64
    for n in nodes:
        dirty_bg = int(_clamp(int(n["ram_mb"] / 256), 64, 256))
        out["per_host"][n["name"]] = {
            "cores": n["cores"],
            "ram_mb": n["ram_mb"],
            "storage": n["storage"],
            "pgbackrest_process_max": max(2, n["cores"] // 4),
            "kernel": {
                "vm.nr_hugepages": hugepages,
                "vm.dirty_background_bytes": dirty_bg * 1048576,
                "vm.dirty_bytes": dirty_bg * 4 * 1048576,
                "vm.swappiness": 1,
                "net.core.somaxconn": 4096,
            },
        }

    # Backup hosts are not cluster members: they only get per-host values
    # (pgBackRest process-max). They do not affect any cluster-wide number.
    for raw in facts.get("backup_nodes") or []:
        n = _effective_node(raw)
        out["per_host"][n["name"]] = {
            "cores": n["cores"],
            "ram_mb": n["ram_mb"],
            "storage": n["storage"],
            "pgbackrest_process_max": max(2, n["cores"] // 4),
        }

    # Overrides are the only escape hatch. Each one is recorded, then the result is re-checked.
    for dotted, value in overrides.items():
        _set_path(out, dotted, value)
        out["inputs"]["overrides"][dotted] = value
    _check_invariants(out)
    return out


# --- Ansible filter wrapper --------------------------------------------------
try:  # Ansible is not needed when the module runs as the manual CLI
    from ansible.errors import AnsibleFilterError
except ImportError:  # pragma: no cover - exercised only outside Ansible
    AnsibleFilterError = AutotuneError


def pg_autotune(facts, overrides=None):
    try:
        return compute(facts, overrides)
    except AutotuneError as exc:
        raise AnsibleFilterError(str(exc)) from exc


class FilterModule(object):
    def filters(self):
        return {"pg_autotune": pg_autotune}
