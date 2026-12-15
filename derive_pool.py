#!/usr/bin/env python3
"""Derive a multi-exit mihomo runtime.yaml from one or more Clash YAML subscriptions.

Features:
- Filters informational pseudo-nodes and unsupported proxy types (preventing mihomo reload 400).
- Deduplicates nodes by exit server address so shared-IP duplicates do not waste slot quota.
- Hash-stable sampling per source (consistent listener port mapping across reloads).
- Allocates one dedicated mixed listener (21000+i) per node so callers can select exits by URL
  without global state mutation or locking.
- Optionally hot-reloads a running mihomo instance via its REST external-controller API.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Dict, List, Tuple

import yaml

INFO_MARKS = (
    "剩余流量",
    "套餐到期",
    "过滤掉",
    "官网",
    "续费",
    "到期时间",
    "流量重置",
    "订阅",
    "到期：",
)
DROP_NAMES = {"DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE", "GLOBAL"}
PROXY_TYPE_WHITELIST = {
    "ss",
    "ssr",
    "vmess",
    "vless",
    "trojan",
    "socks5",
    "http",
    "anytls",
    "hysteria",
    "hysteria2",
    "tuic",
    "wireguard",
    "ssh",
    "snell",
}


def load_sources(sources_file: Path, default_quota: int) -> List[Tuple[str, int]]:
    env_raw = os.environ.get("PROXY_POOL_SOURCES", "").strip()
    if env_raw:
        out: List[Tuple[str, int]] = []
        for item in env_raw.split(","):
            item = item.strip()
            if not item:
                continue
            if ":" in item and item.rsplit(":", 1)[1].isdigit():
                name, q = item.rsplit(":", 1)
                out.append((name.strip(), max(1, int(q))))
            else:
                out.append((item, default_quota))
        return out

    if sources_file.exists():
        out = []
        for ln in sources_file.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            parts = ln.split()
            q = max(1, int(parts[1])) if len(parts) >= 2 and parts[1].isdigit() else default_quota
            out.append((parts[0], q))
        if out:
            return out

    return [("config.yaml", default_quota)]


def derive(
    clash_dir: Path,
    sources: List[Tuple[str, int]],
    dst: Path,
    mixed_port: int,
    api_port: int,
    base_port: int,
    max_listeners: int,
) -> int:
    merged: List[Dict] = []
    seen_names: set[str] = set()
    seen_srv: set[str] = set()
    report: List[str] = []

    for name, quota in sources:
        src = clash_dir / name
        if not src.exists():
            report.append(f"{name}:missing")
            continue
        try:
            cfg = yaml.safe_load(src.read_text(encoding="utf-8", errors="ignore")) or {}
        except Exception as exc:
            report.append(f"{name}:parse_error({type(exc).__name__})")
            continue

        cand: List[Dict] = []
        for p in cfg.get("proxies") or []:
            if not isinstance(p, dict):
                continue
            key = p.get("name")
            srv = str(p.get("server") or "").strip().lower()
            if not key or not srv or key in DROP_NAMES:
                continue
            if any(m in str(key) for m in INFO_MARKS):
                continue
            if str(p.get("type") or "").lower() not in PROXY_TYPE_WHITELIST:
                continue
            p = dict(p)
            for str_field in ("sni", "servername", "client-fingerprint"):
                if str_field in p and not isinstance(p[str_field], str):
                    p.pop(str_field, None)
            if srv in seen_srv:
                continue
            seen_srv.add(srv)
            cand.append(p)

        cand.sort(key=lambda item: hashlib.md5(str(item.get("name")).encode("utf-8")).hexdigest())
        picked = cand[:quota]
        report.append(f"{name}:{len(cand)}->{len(picked)}")
        for p in picked:
            key = str(p["name"])
            if key in seen_names:
                key = f"{key}#{name.split('.')[0]}"
                p["name"] = key
            seen_names.add(key)
            merged.append(p)

    merged = merged[:max_listeners]
    listeners = [
        {
            "name": f"n{i}",
            "type": "mixed",
            "port": base_port + i,
            "listen": "127.0.0.1",
            "udp": False,
            "proxy": p["name"],
        }
        for i, p in enumerate(merged)
    ]

    runtime = {
        "mixed-port": mixed_port,
        "external-controller": f"127.0.0.1:{api_port}",
        "mode": "global",
        "log-level": "warning",
        "allow-lan": False,
        "proxies": merged,
        "listeners": listeners,
    }
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(yaml.safe_dump(runtime, allow_unicode=True, sort_keys=False), encoding="utf-8")
    print(f"[derive_pool] {', '.join(report)} => {len(merged)} nodes, {len(listeners)} listeners -> {dst}")
    return len(merged)


def reload_mihomo(api_port: int, runtime_path: Path) -> None:
    req = urllib.request.Request(
        f"http://127.0.0.1:{api_port}/configs?force=true",
        method="PUT",
        headers={"Content-Type": "application/json"},
        data=json.dumps({"path": str(runtime_path), "payload": ""}).encode("utf-8"),
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()
    print(f"[derive_pool] hot-reloaded mihomo on 127.0.0.1:{api_port}")


def main() -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Derive multi-exit mihomo runtime.yaml from Clash subscriptions")
    ap.add_argument("--clash-dir", type=Path, default=Path(os.environ.get("CLASH_DIR", Path.home() / ".config" / "clash")))
    ap.add_argument("--sources-file", type=Path, default=here / "sources.txt")
    ap.add_argument("--output", type=Path, default=Path(os.environ.get("MIHOMO_CONFIG", Path.home() / ".config" / "mihomo" / "runtime.yaml")))
    ap.add_argument("--mixed-port", type=int, default=int(os.environ.get("MIHOMO_MIXED_PORT", "17700")))
    ap.add_argument("--api-port", type=int, default=int(os.environ.get("MIHOMO_API_PORT", "19090")))
    ap.add_argument("--base-port", type=int, default=int(os.environ.get("MIHOMO_LISTENER_BASE_PORT", "21000")))
    ap.add_argument("--max-listeners", type=int, default=int(os.environ.get("MIHOMO_MAX_LISTENERS", "384")))
    ap.add_argument("--default-quota", type=int, default=int(os.environ.get("MIHOMO_DEFAULT_QUOTA", "64")))
    ap.add_argument("--reload", action="store_true", help="Hot-reload running mihomo after writing runtime.yaml")
    args = ap.parse_args()

    sources = load_sources(args.sources_file, args.default_quota)
    count = derive(
        clash_dir=args.clash_dir.expanduser(),
        sources=sources,
        dst=args.output.expanduser(),
        mixed_port=args.mixed_port,
        api_port=args.api_port,
        base_port=args.base_port,
        max_listeners=args.max_listeners,
    )
    if count == 0:
        print("[derive_pool] WARNING: 0 valid proxies derived. Check clash_dir and sources.txt.", file=sys.stderr)
        return 1
    if args.reload:
        try:
            reload_mihomo(args.api_port, args.output.expanduser())
        except Exception as exc:
            print(f"[derive_pool] reload failed (is mihomo running?): {exc}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
