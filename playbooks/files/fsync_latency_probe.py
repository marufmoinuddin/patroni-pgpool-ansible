#!/usr/bin/env python3
"""WAL fsync latency probe (Architecture Roadmap §6: etcd's p99 must stay < 10 ms).

Measures the same syscall path etcd's WAL uses: an 8 KiB append followed by
fdatasync. Percentiles come from every sample, so this is a measurement on the
node's own filesystem rather than an estimate inferred from another benchmark.

Run it on the filesystem that holds the etcd data directory (default
/var/lib/etcd), ideally while the cluster is under its expected write load.

  ./fsync_latency_probe.py /var/lib/etcd/wal_probe.tmp
  ./fsync_latency_probe.py --samples 5000 --max-p99 10 /var/lib/etcd/wal_probe.tmp

Exit codes: 0 = p99 within budget (or no budget given), 1 = p99 over budget.

NOTE: pass a path on the etcd data directory's filesystem, and expect the probe
file to be deleted afterwards. Running it in /tmp measures the wrong device.
"""

import argparse
import os
import statistics
import sys
import time

BLOCK_SIZE = 8192  # etcd WAL record size used by the roadmap's reference test


def measure(path: str, iterations: int, preallocate: bool = False) -> list:
    """Time 8 KiB append + fdatasync cycles.

    preallocate matters more than it looks: etcd preallocates WAL segments, so
    its writes land inside an already-allocated extent. A probe that merely
    appends measures the filesystem *allocating* blocks - on qcow2 that means
    COW metadata work, which can dominate the number and misattribute a
    hypervisor cost to fsync. With preallocate the extent exists first.
    """
    block = b"\0" * BLOCK_SIZE
    samples = []
    total = iterations * BLOCK_SIZE
    with open(path, "wb", buffering=0) as handle:
        if preallocate:
            os.posix_fallocate(handle.fileno(), 0, total)
        for _ in range(iterations):
            started = time.monotonic()
            handle.write(block)
            os.fdatasync(handle.fileno())
            samples.append((time.monotonic() - started) * 1000.0)  # ms
    os.unlink(path)
    return sorted(samples)


def percentile(samples: list, pct: float) -> float:
    if not samples:
        return float("nan")
    index = min(len(samples) - 1, max(0, int(round(pct / 100.0 * len(samples))) - 1))
    return samples[index]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", help="probe file path, on the etcd data directory's filesystem")
    parser.add_argument("--samples", type=int, default=2000, help="number of write+fdatasync cycles (default 2000)")
    parser.add_argument("--max-p99", type=float, default=None, metavar="MS",
                        help="fail (exit 1) if p99 exceeds this many milliseconds; roadmap target is 10")
    parser.add_argument("--preallocate", action="store_true",
                        help="fallocate the extent first, like etcd's preallocated WAL segment "
                             "(without it the probe also measures block allocation / qcow2 COW)")
    args = parser.parse_args()

    if os.path.exists(args.path):
        sys.exit(f"refusing to overwrite existing file: {args.path}")

    samples = measure(args.path, args.samples, args.preallocate)

    mode = "preallocated extent" if args.preallocate else "growing file"
    print(f"probe        : {args.path} ({args.samples} x {BLOCK_SIZE}B + fdatasync, {mode})")
    print(f"p50          : {percentile(samples, 50):.3f} ms")
    print(f"p90          : {percentile(samples, 90):.3f} ms")
    print(f"p99          : {percentile(samples, 99):.3f} ms")
    print(f"p99.9        : {percentile(samples, 99.9):.3f} ms")
    print(f"max          : {samples[-1]:.3f} ms")
    print(f"mean         : {statistics.mean(samples):.3f} ms")

    if args.max_p99 is None:
        return 0
    p99 = percentile(samples, 99)
    if p99 > args.max_p99:
        print(f"FAIL: p99 {p99:.3f} ms exceeds the {args.max_p99:.1f} ms budget")
        return 1
    print(f"PASS: p99 {p99:.3f} ms within the {args.max_p99:.1f} ms budget")
    return 0


if __name__ == "__main__":
    sys.exit(main())
