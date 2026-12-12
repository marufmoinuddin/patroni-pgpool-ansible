#!/usr/bin/env bash
# Calibrate the calculator's per-connection memory estimate (10 MB idle).
# Run on a PG node as postgres after load; prints average RSS per backend.
ps -u postgres -o rss=,cmd= | awk '/postgres:/ && !/(checkpointer|background writer|walwriter|autovacuum launcher|logical|archiver|walsender|startup)/ {n++; s+=$1} END {if(n) printf "backends=%d avg_rss_mb=%.1f\n", n, s/n/1024; else print "no client backends"}'
