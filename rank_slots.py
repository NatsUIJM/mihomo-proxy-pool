#!/usr/bin/env python3
"""Measure end-to-end latency across mihomo per-node listeners and write slots_live.txt.

Reads listener ports from ~/.config/mihomo/runtime.yaml (or an existing slots file),
probes a target URL through each port concurrently, sorts usable slots by latency,
and writes the fastest K ports to slots_live.txt.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional, Tuple


def discover_ports(mihomo_config: Path, fallback_file: Optional[Path]) -> List[int]:
    if mihomo_config.exists():
        txt = mihomo_config.read_text(encoding="utf-8", errors="ignore")
        ports = [int(m.group(1)) for m in re.finditer(r"- name: n\d+\n\s+type: mixed\n\s+port: (\d+)", txt)]
        if ports:
            return sorted(set(ports))
    if fallback_file and fallback_file.exists():
        ports = [int(x) for x in fallback_file.read_text(encoding="utf-8").split() if x.strip().isdigit()]
        if ports:
            return sorted(set(ports))
    return []


def probe(port: int, url: str, timeout: float) -> Tuple[int, Optional[float]]:
    proxy = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "mihomo-proxy-pool/1.0"})
        with opener.open(req, timeout=timeout) as resp:
            resp.read(64)
        return port, time.time() - t0
    except Exception:
        return port, None


def main() -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Rank mihomo per-node listener slots by latency")
    ap.add_argument("--url", default="https://www.gstatic.com/generate_204", help="HTTP/HTTPS probe URL")
    ap.add_argument("--max-latency", type=float, default=3.5, help="Drop slots slower than this (seconds)")
    ap.add_argument("--timeout", type=float, default=8.0, help="Per-slot socket timeout (seconds)")
    ap.add_argument("--keep", type=int, default=40, help="Keep at most N fastest slots")
    ap.add_argument("--workers", type=int, default=12, help="Concurrent probe workers")
    ap.add_argument(
        "--mihomo-config",
        type=Path,
        default=Path(os.environ.get("MIHOMO_CONFIG", str(Path.home() / ".config" / "mihomo" / "runtime.yaml"))),
    )
    ap.add_argument("--output", type=Path, default=here / "slots_live.txt")
    ap.add_argument("--restart-launchd-label", default="", help="Optional macOS launchd label to kickstart after write")
    args = ap.parse_args()

    ports = discover_ports(args.mihomo_config.expanduser(), args.output.expanduser())
    if not ports:
        print("No listener ports discovered. Run derive_pool.py first.", flush=True)
        return 1

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        results = list(ex.map(lambda p: probe(p, args.url, args.timeout), ports))

    ok = sorted(
        ((p, t) for p, t in results if t is not None and t <= args.max_latency),
        key=lambda x: x[1],
    )[: args.keep]

    if not ok:
        print("No usable slot met latency threshold; keeping previous list.", flush=True)
        return 1

    args.output.expanduser().write_text("\n".join(str(p) for p, _ in ok) + "\n", encoding="utf-8")
    print(
        f"kept {len(ok)}/{len(ports)} slots, fastest {ok[0][0]} ({ok[0][1]:.2f}s), "
        f"slowest {ok[-1][0]} ({ok[-1][1]:.2f}s) -> {args.output}",
        flush=True,
    )

    if args.restart_launchd_label:
        subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{args.restart_launchd_label}"],
            capture_output=True,
            timeout=15,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
