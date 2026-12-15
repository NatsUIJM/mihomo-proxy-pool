#!/usr/bin/env python3
"""Clash 订阅源质量探针：静态特征 -> mihomo 实测可达 -> 可选 Exa 真请求抽样。

用法：
  uv run python source_probe.py <url或本地yaml> [更多...]
  uv run --extra probe python source_probe.py --sample 150 --exa 10 <url>

  --sample N   每源最多抽样多少个节点测可达（默认 150）
  --exa M      额外对可达节点里的前 M 个发真实 Exa MCP 匿名请求，验证 429（需 --extra probe）
  --ports      指定 mihomo 的 mixed/external 端口（默认自动找空闲）
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import ipaddress
import json
import os
import pathlib
import random
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

try:
    import yaml
except ImportError:
    sys.exit("需要 pyyaml：uv run python source_probe.py ...")

MIHOMO = pathlib.Path(os.environ.get("MIHOMO_BIN", str(pathlib.Path.home() / "bin" / "mihomo"))).expanduser()
NON_TUNNEL = {"http", "socks5", "socks", "http-header"}
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) source-probe/1.0"


def fetch(src: str, workdir: pathlib.Path) -> pathlib.Path:
    if "://" not in src:
        p = pathlib.Path(src).expanduser()
        if not p.exists():
            raise FileNotFoundError(src)
        return p
    name = src.split("/")[-1].split("?")[0] or "sub"
    if not name.endswith((".yaml", ".yml")):
        name += ".yaml"
    out = workdir / name
    req = urllib.request.Request(src, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=40) as r:
        out.write_bytes(r.read())
    return out


def parse(path: pathlib.Path):
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception as e:
        return None, f"yaml 解析失败: {type(e).__name__}"
    if not isinstance(cfg, dict):
        return None, "不是 Clash 配置（可能是 base64 v2ray 格式）"
    raw = cfg.get("proxies")
    if raw is None:
        return None, "没有 proxies 键"
    if not isinstance(raw, list):
        return None, "proxies 不是列表"
    return [p for p in raw if isinstance(p, dict)], None


def is_fake(host, port) -> bool:
    h = str(host or "").strip().lower()
    if not h:
        return True
    try:
        p = int(port)
        if p <= 1 or p > 65535:
            return True
    except Exception:
        return True
    if h.endswith(".local") or h.endswith(".lan") or h.endswith(".internal"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_reserved
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return True
        if ip in ipaddress.ip_network("192.0.2.0/24"):
            return True
    except ValueError:
        pass
    return False


def static_features(proxies):
    n = len(proxies)
    fake = sum(1 for p in proxies if is_fake(p.get("server"), p.get("port")))
    types = collections.Counter(str(p.get("type") or "?").lower() for p in proxies)
    tunnel = [
        p
        for p in proxies
        if not is_fake(p.get("server"), p.get("port"))
        and str(p.get("type") or "").lower() not in NON_TUNNEL
    ]
    hosts = {str(p.get("server") or "").lower() for p in tunnel}
    return {
        "n": n,
        "tunnel": len(tunnel),
        "fake_pct": round(100 * fake / max(1, n), 1),
        "uniq_ratio": round(len(hosts) / max(1, len(tunnel)), 2),
        "types": dict(types.most_common(5)),
        "tunnel_nodes": tunnel,
    }


def free_port(start: int) -> int:
    for p in range(start, start + 200):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("找不到空闲端口")


def kill_own(ports):
    for port in ports:
        try:
            out = subprocess.run(
                ["lsof", "-nP", f"-iTCP:{port}", "-t"],
                capture_output=True,
                text=True,
            ).stdout.split()
        except Exception:
            continue
        for pid in set(out):
            try:
                comm = subprocess.run(
                    ["ps", "-p", pid, "-o", "comm="],
                    capture_output=True,
                    text=True,
                ).stdout.strip()
            except Exception:
                comm = ""
            if "mihomo" in comm.lower():
                subprocess.run(["kill", "-9", pid], capture_output=True)


def api_get(api_port, path, timeout=10):
    with urllib.request.urlopen(f"http://127.0.0.1:{api_port}{path}", timeout=timeout) as r:
        return json.loads(r.read().decode())


def api_put(api_port, path, body, timeout=10):
    req = urllib.request.Request(
        f"http://127.0.0.1:{api_port}{path}",
        method="PUT",
        headers={"Content-Type": "application/json"},
        data=json.dumps(body).encode(),
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def start_mihomo(nodes, mixed, api_port, workdir):
    doc = {
        "mixed-port": mixed,
        "external-controller": f"127.0.0.1:{api_port}",
        "mode": "global",
        "log-level": "error",
        "proxies": nodes,
    }
    cfg = workdir / "probe.yaml"
    cfg.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    mmdb_src = pathlib.Path.home() / ".config" / "mihomo" / "Country.mmdb"
    if mmdb_src.exists() and not (workdir / "Country.mmdb").exists():
        (workdir / "Country.mmdb").write_bytes(mmdb_src.read_bytes())
    proc = subprocess.Popen(
        [str(MIHOMO), "-d", str(workdir), "-f", str(cfg)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(50):
        try:
            api_get(api_port, "/version", 2)
            return proc
        except Exception:
            time.sleep(0.4)
    proc.kill()
    raise RuntimeError("mihomo 启动失败（检查节点配置是否合法）")


def measure_alive(api_port, timeout_ms=5000):
    d = api_get(
        api_port,
        f"/group/GLOBAL/delay?url=http://www.gstatic.com/generate_204&timeout={timeout_ms}",
        timeout=timeout_ms / 1000 + 180,
    )
    return {k: v for k, v in d.items() if isinstance(v, int) and v > 0 and k != "DIRECT"}


async def exa_once(proxy_url, timeout=25):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    def factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(
            headers=headers,
            timeout=httpx.Timeout(25),
            proxy=proxy_url,
            follow_redirects=True,
            trust_env=False,
        )

    try:
        async with streamablehttp_client(
            "https://mcp.exa.ai/mcp",
            headers={"User-Agent": UA},
            httpx_client_factory=factory,
        ) as (r, w, _):
            async with ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), timeout)
                await asyncio.wait_for(
                    s.call_tool("web_search_exa", {"query": "hello world", "numResults": 1}),
                    timeout,
                )
                return "ok"
    except Exception as e:
        m = str(e).lower()
        if "429" in m or "rate" in m or "quota" in m:
            return "429"
        if "timeout" in m:
            return "timeout"
        return "err"


async def exa_probe(nodes, alive_names, mixed, api_port, limit):
    proxy = f"http://127.0.0.1:{mixed}"
    stats = {"ok": 0, "429": 0, "timeout": 0, "err": 0}
    for i, name in enumerate(alive_names[:limit], 1):
        try:
            api_put(api_port, "/proxies/GLOBAL", {"name": name})
        except Exception:
            continue
        st = await exa_once(proxy)
        stats[st] = stats.get(st, 0) + 1
        print(f"    [{i:2d}/{min(limit, len(alive_names))}] {st:7s} {name[:44]}")
    return stats


def probe_one(src, sample, exa_n, ports):
    with tempfile.TemporaryDirectory(prefix="srcprobe-") as td:
        workdir = pathlib.Path(td)
        result = {"src": src}
        try:
            path = fetch(src, workdir)
            proxies, err = parse(path)
        except Exception as e:
            result["err"] = f"拉取失败: {e}"
            return result
        if proxies is None:
            result["err"] = err
            return result
        if not proxies:
            result["err"] = "proxies 为空"
            return result

        f = static_features(proxies)
        result.update({k: f[k] for k in ("n", "tunnel", "fake_pct", "uniq_ratio", "types")})
        if f["fake_pct"] >= 90:
            result["verdict"] = "假节点源，直接淘汰"
            return result

        cand = f["tunnel_nodes"]
        if len(cand) > sample:
            cand = random.Random(42).sample(cand, sample)
        if not cand:
            result["err"] = "没有可用隧道节点"
            return result

        seen, uniq = set(), []
        for p in cand:
            p = dict(p)
            nm = str(p.get("name") or "node")
            base, i = nm, 1
            while nm in seen:
                i += 1
                nm = f"{base}#{i}"
            seen.add(nm)
            p["name"] = nm
            uniq.append(p)

        mixed, api_port = ports
        kill_own(ports)
        try:
            proc = start_mihomo(uniq, mixed, api_port, workdir)
        except Exception as e:
            result["err"] = str(e)
            return result
        try:
            alive = measure_alive(api_port)
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=6)
            except Exception:
                proc.kill()
            kill_own(ports)

        result["sampled"] = len(uniq)
        result["alive"] = len(alive)
        result["alive_pct"] = round(100 * len(alive) / len(uniq), 1)
        if alive:
            lat = sorted(alive.values())
            result["p50_ms"] = lat[len(lat) // 2]

        if exa_n and alive:
            kill_own(ports)
            proc = start_mihomo(uniq, mixed, api_port, workdir)
            try:
                result["exa"] = asyncio.run(exa_probe(uniq, list(alive), mixed, api_port, exa_n))
            finally:
                try:
                    proc.terminate()
                    proc.wait(timeout=6)
                except Exception:
                    proc.kill()
                kill_own(ports)

        ap = result.get("alive_pct", 0)
        result["verdict"] = "值得接入" if ap >= 60 else ("淘汰" if ap <= 20 else "中间态，建议实测目标站")
        return result


def main():
    ap = argparse.ArgumentParser(description="Clash 代理源质量探针")
    ap.add_argument("sources", nargs="+", help="订阅 URL 或本地 yaml 路径")
    ap.add_argument("--sample", type=int, default=150, help="每源抽样节点上限")
    ap.add_argument("--exa", type=int, default=0, help="对前 M 个可达节点发真实 Exa 请求")
    ap.add_argument("--ports", nargs=2, type=int, metavar=("MIXED", "API"))
    a = ap.parse_args()

    if not MIHOMO.exists():
        sys.exit(f"找不到 mihomo: {MIHOMO}（可通过 MIHOMO_BIN 指定路径）")
    if a.ports:
        ports = tuple(a.ports)
    else:
        m = free_port(18555)
        ports = (m, free_port(m + 1000))

    rows = []
    for src in a.sources:
        print(f"\n=== {src} ===")
        r = probe_one(src, a.sample, a.exa, ports)
        rows.append(r)
        if "err" in r:
            print(f"  失败：{r['err']}")
            continue
        print(
            f"  节点 {r['n']}（隧道 {r['tunnel']}，假 {r['fake_pct']}%，"
            f"唯一比 {r['uniq_ratio']}）"
        )
        print(
            f"  抽样 {r.get('sampled')} -> 可达 {r.get('alive')} "
            f"({r.get('alive_pct')}%) p50={r.get('p50_ms')}ms"
        )
        if "exa" in r:
            print(f"  Exa 验证：{r['exa']}")
        print(f"  判定：{r.get('verdict')}")

    out = pathlib.Path("source_probe_result.json")
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已写入 {out}")


if __name__ == "__main__":
    main()
