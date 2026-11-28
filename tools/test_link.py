#!/usr/bin/env python3
"""Автотест драйвера лидара на PTY-эмуляторе (без железа).

    ./venv/bin/python tools/test_link.py

Проверяет: разбор пакетов, CRC, скорость, консоль LDS и возобновление потока
после консоли, а также «тишину» при остановленном моторе.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import tty
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import fake_lidar                                   # noqa: E402
from server.lidar_link import LidarLink, Settings    # noqa: E402

FAILED: list[str] = []


def check(name: str, cond: bool, extra: str = ""):
    mark = "OK  " if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {extra}" if extra else ""), flush=True)
    if not cond:
        FAILED.append(name)


def main() -> int:
    master, slave = os.openpty()
    name = os.ttyname(slave)
    tty.setraw(slave)
    os.set_blocking(master, False)

    lid = fake_lidar.FakeLidar(master, name, 300.0, 8.0)
    threading.Thread(target=lid.read_console, daemon=True).start()
    threading.Thread(target=lid.stream, daemon=True).start()

    link = LidarLink(name, Settings())
    link.open()
    try:
        time.sleep(1.5)
        st = link.stats()
        check("поток пошёл", st["state"] == "streaming",
              f"state={st['state']} packets={st['packets']}")
        check("пакеты разбираются", st["packets"] > 300, f"packets={st['packets']}")
        check("CRC чистая", st["crc_errors"] == 0, f"crc={st['crc_errors']}")
        check("rpm около 300", 280 <= st["rpm"] <= 320, f"rpm={st['rpm']}")
        check("обороты собираются", st["scans"] >= 3, f"scans={st['scans']}")

        snap = link.snapshot()
        scan = snap["scan"]
        valid = sum(1 for i, d in enumerate(scan["d"]) if d > 0)
        check("лучи в скане", valid > 250, f"valid={valid}/360")
        near = min(d for d in scan["d"] if d > 0)
        check("дистанции правдоподобны", 100 < near < 6000, f"min={near} мм")
        check("кольцо готовых сканов", len(snap["ready"]) >= 1,
              f"ready={len(snap['ready'])}")

        # --- консоль LDS ---
        r = link.console(["GetVersion"], 1.5)
        check("консоль отвечает", r["ok"] and "Piccolo" in (r["reply"] or ""),
              (r["reply"] or "").split("\n")[0][:60])
        check("поток возобновился после консоли", r["stream_resumed"] is True,
              f"resumed={r['stream_resumed']}")

        before = link.stats()["packets"]
        time.sleep(1.2)
        after = link.stats()
        check("данные идут после консоли", after["packets"] > before + 100,
              f"{before} -> {after['packets']}")
        check("состояние снова streaming", after["state"] == "streaming",
              f"state={after['state']} age={after['last_packet_age']}")

        # --- мотор выключен: лидар молчит ---
        lid.stop.set()
        time.sleep(0.4)
        time.sleep(2.6)
        st = link.stats()
        check("тишина распознаётся", st["state"] in ("silent", "stalled"),
              f"state={st['state']} age={st['last_packet_age']}")
    finally:
        link.close()
        try:
            os.close(master)
            os.close(slave)
        except OSError:
            pass

    print()
    if FAILED:
        print(f"ПРОВАЛЕНО: {len(FAILED)} — " + ", ".join(FAILED))
        return 1
    print("все проверки пройдены")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
