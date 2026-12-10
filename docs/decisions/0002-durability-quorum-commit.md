# ADR 0002 — Durability via quorum commit (not FIRST-1 sync)

- **Status:** Accepted (shipped default `synchronous_mode: "quorum"`)
- **Evidence:** [architecture-roadmap.md](../architecture-roadmap.md) §4,
  [operations/r1-access-layer-validation.md](../operations/r1-access-layer-validation.md) §4.4,
  `variables.yaml.example` (`patroni_synchronous_mode`)

## Context

The cluster must state its durability honestly. Patroni's own documentation warns:

> "Turning on synchronous_mode does not guarantee multi node durability of commits
> under all circumstances. When no suitable standby is available, primary server will
> still accept writes, but does not guarantee their replication."

So `synchronous_mode: true` alone cannot support a claim of zero RPO. Two stricter
options exist: `synchronous_mode_strict` (blocks writes when no sync standby exists —
loses write availability) and `synchronous_mode: quorum`.

## Decision

Default to **`synchronous_mode: quorum`**, and state the guarantee as
*"zero acknowledged-commit loss under any single failure, with strict or quorum commit
configured"* — never unconditional "RPO 0".

## Evidence

A measured A/B on the live 3-node lab, then a fresh run with per-transaction sampling
(9,644 quorum / 9,118 FIRST-1 samples):

| | FIRST-1 (`true`) | Quorum | Delta |
|---|---|---|---|
|Throughput | 228 TPS | **241 TPS** | +6% |
| Commit latency (avg) | 35.1 ms | **33.2 ms** | −5% |
| p99 | 64.3 ms | **60.6 ms** | −6% |
| p99.9 | 158.2 ms | **89.5 ms** | −43% |
| max | 181.9 ms | **103.8 ms** | −43% |

The mechanism is the point: with quorum, **a slow standby no longer sets commit
latency for every client**, because the other voter can acknowledge. With one standby
killed, writes continued while Patroni rewrote `synchronous_standby_names` to
`ANY 1 (<remaining standby>)`; FIRST-1 instead fell back to asynchronous replication,
opening an RPO window.

Hard-crash campaigns: **0 lost acknowledged commits** in both modes (50 runs FIRST-1,
10 runs quorum), 0 split-brain samples.

## Consequences

- **Positive:** better throughput and a much shorter tail, plus continued write
  availability when one standby dies.
- **Accepted trade-off:** commits block when **no** voters remain (i.e. the primary is
  the only node left) — which is the correct behaviour for this durability claim.
- **Cost:** `synchronous_node_count` and the voter set must be understood; on exactly
  3 nodes this is N+1, not N+2, for both etcd and Patroni at once (roadmap §6).
- **Verification:** the config is asserted in `variables.yaml.example`; the A/B
  procedure is in the R1 runbook §4.4. Re-run it after upgrading Patroni or PostgreSQL.

## Alternatives considered

| Option | Outcome |
|---|---|
| `synchronous_mode: true` (FIRST-1) | Rejected as default — async fallback opens an RPO window; slower tail. |
| `synchronous_mode_strict` | Not chosen — blocks writes when no sync standby exists (write-availability loss for a telco write path). Still available for operators who prefer it. |
