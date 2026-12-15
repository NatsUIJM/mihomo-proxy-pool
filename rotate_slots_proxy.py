#!/usr/bin/env python3
"""Rotating HTTP CONNECT proxy over dedicated mihomo per-node listeners.

Each incoming TCP connection is routed in round-robin order to a distinct local mihomo listener
(one port = one upstream node = one exit IP), with automatic failure cooldown.

Endpoints:
- Proxy listener:   ROTATE_HOST:ROTATE_PORT  (default 127.0.0.1:17800)
- Control listener: ROTATE_HOST:CONTROL_PORT (default 127.0.0.1:17811)
  - GET  /state  -> JSON pool state (slot count, cooling ports, active tunnels)
  - POST /drain  -> close all active tunnels so clients rotate exits immediately
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Dict, List, Set

LISTEN_HOST = os.environ.get("ROTATE_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("ROTATE_PORT", "17800"))
CONTROL_PORT = int(os.environ.get("CONTROL_PORT", "17811"))
CONFIG_PATH = Path(os.environ.get("MIHOMO_CONFIG", str(Path.home() / ".config" / "mihomo" / "runtime.yaml"))).expanduser()
SLOTS_LIVE_FILE = Path(
    os.environ.get("SLOTS_LIVE_FILE", str(Path(__file__).resolve().parent / "slots_live.txt"))
).expanduser()
COOLDOWN = float(os.environ.get("ROTATE_COOLDOWN_SEC", "300"))

bad_until: Dict[int, float] = {}
_rr = 0
_active: Set[asyncio.StreamWriter] = set()
_slots_cache: List[int] = []
_slots_mtimes: tuple[float, float] = (0.0, 0.0)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def load_slots() -> List[int]:
    global _slots_cache, _slots_mtimes
    mt = (_mtime(SLOTS_LIVE_FILE), _mtime(CONFIG_PATH))
    if _slots_cache and mt == _slots_mtimes:
        return _slots_cache
    _slots_mtimes = mt

    if SLOTS_LIVE_FILE.exists():
        ports = [int(x) for x in SLOTS_LIVE_FILE.read_text(encoding="utf-8").split() if x.strip().isdigit()]
        if ports:
            _slots_cache = sorted(set(ports))
            return _slots_cache

    if CONFIG_PATH.exists():
        txt = CONFIG_PATH.read_text(encoding="utf-8", errors="ignore")
        ports = [int(m.group(1)) for m in re.finditer(r"- name: n\d+\n\s+type: mixed\n\s+port: (\d+)", txt)]
        if ports:
            _slots_cache = sorted(set(ports))
            return _slots_cache

    _slots_cache = list(range(21000, 21064))
    return _slots_cache


def pick_slot() -> int:
    global _rr
    slots = load_slots()
    now = time.time()
    healthy = [p for p in slots if bad_until.get(p, 0.0) < now]
    pool = healthy or slots
    _rr = (_rr + 1) % len(pool)
    return pool[_rr]


def mark_bad(port: int) -> None:
    bad_until[port] = time.time() + COOLDOWN


async def pump(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    r2: asyncio.StreamReader,
    w2: asyncio.StreamWriter,
) -> None:
    async def one_way(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await src.read(65536)
                if not data:
                    break
                dst.write(data)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                dst.close()
            except Exception:
                pass

    await asyncio.gather(one_way(reader, w2), one_way(r2, writer))


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
    except Exception:
        writer.close()
        return
    try:
        first = head.split(b"\r\n", 1)[0].decode("latin-1")
        method, target, _ = first.split(" ", 2)
    except Exception:
        writer.close()
        return

    if method.upper() == "CONNECT":
        hostport = target
        for _ in range(4):
            port = pick_slot()
            try:
                r2, w2 = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
                w2.write(f"CONNECT {hostport} HTTP/1.1\r\nHost: {hostport}\r\n\r\n".encode("latin-1"))
                await asyncio.wait_for(w2.drain(), 5)
                resp = await asyncio.wait_for(r2.readuntil(b"\r\n\r\n"), 10)
                if b" 200" in resp.split(b"\r\n", 1)[0]:
                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    await writer.drain()
                    _active.add(writer)
                    try:
                        await pump(reader, writer, r2, w2)
                    finally:
                        _active.discard(writer)
                    return
                mark_bad(port)
                w2.close()
            except Exception:
                mark_bad(port)
        writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        return

    for _ in range(4):
        port = pick_slot()
        try:
            r2, w2 = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
            w2.write(head)
            await asyncio.wait_for(w2.drain(), 5)
            _active.add(writer)
            try:
                await pump(reader, writer, r2, w2)
            finally:
                _active.discard(writer)
            return
        except Exception:
            mark_bad(port)
    writer.close()


async def control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    except Exception:
        writer.close()
        return
    line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    _, path, *_ = (line.split(" ") + ["", ""])[:3]
    now = time.time()
    if path.startswith("/drain"):
        n = len(_active)
        for w in list(_active):
            try:
                w.close()
            except Exception:
                pass
        _active.clear()
        body = {"drained": n}
    else:
        slots = load_slots()
        body = {
            "slots": len(slots),
            "cooling": sorted(p for p, t in bad_until.items() if t > now),
            "active": len(_active),
        }
    raw = json.dumps(body).encode("utf-8")
    writer.write(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
        + str(len(raw)).encode("ascii")
        + b"\r\n\r\n"
        + raw
    )
    try:
        await writer.drain()
    except Exception:
        pass
    writer.close()


async def main() -> None:
    slots = load_slots()
    srv = await asyncio.start_server(handle, LISTEN_HOST, LISTEN_PORT)
    ctl = await asyncio.start_server(control, LISTEN_HOST, CONTROL_PORT)
    print(
        f"rotate-slots proxy on {LISTEN_HOST}:{LISTEN_PORT} "
        f"(control :{CONTROL_PORT}), slots={len(slots)}",
        flush=True,
    )
    async with srv, ctl:
        await asyncio.gather(srv.serve_forever(), ctl.serve_forever())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
