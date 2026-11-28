#!/usr/bin/env python3
"""Эмулятор лидара Neato XV-11 на виртуальном последовательном порту (PTY).

Нужен, чтобы проверять весь стек без железа: создаётся пара псевдо-терминалов,
одна сторона отдаётся серверу как «порт лидара», вторая пишет корректные
пакеты 0xFA ... с настоящей контрольной суммой.

    ./venv/bin/python tools/fake_lidar.py                 # создать PTY и печатать путь
    ./venv/bin/python tools/fake_lidar.py --rpm 300 --noise 10
    # путь к порту пишется в data/fake_port.txt

Что умеет:
  * 90 пакетов на оборот, 4 луча в пакете, CRC как у настоящего LDS;
  * «комната» 6 x 4.5 м со стенами, бегающим объектом и мусором;
  * отвечает на консоль LDS по ESC: GetVersion, Help, RPS, Timing,
    TestEncoder, GetCal, Log (чтобы проверить вкладку «Консоль LDS»).
"""

from __future__ import annotations

import argparse
import math
import os
import random
import select
import signal
import sys
import termios
import threading
import time
import tty
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)

PACKETS_PER_REV = 90
POINTS_PER_REV = 360

VERSION_TEXT = """Piccolo Laser Distance Scanner
Copyright (c) 2009-2011 Neato Robotics, Inc.
All Rights Reserved

Loader    V2.5.14010
CPU    F2802x/c001
Serial    FAKE0000AA-0000001
LastCal   5371726C
Runtime    V2.6.15295
"""

HELP_TEXT = """  GetVersion
  Help
  Log
  SaveCal
  SetBaud
  SetSerial
  Upload
  Wanderer
  Calibrate b16 b8 SunBlind loop2AA loop155
  GetCal A B C LPT LFL LFT LFH IMX IB LPI LCH LPD ANG
  SetCal A B C LPT LFL LFT LFH IMX IB LPI LCH LPD ANG
  Spin Fake DotX DotI Text Hash Timing Foto RPS Pac
  TestEncoder
"""


def checksum(data: bytes) -> int:
    chk32 = 0
    for i in range(10):
        chk32 = (chk32 << 1) + (data[2 * i] | (data[2 * i + 1] << 8))
    return ((chk32 & 0x7FFF) + (chk32 >> 15)) & 0x7FFF


# ------------------------------------------------------------------ сцена
class Scene:
    """Комната 6.0 x 4.5 м, лидар в точке (1.5, 1.5), плюс движущийся круг."""

    def __init__(self, w=6000.0, h=4500.0, seed=7):
        self.w, self.h = w, h
        self.rng = random.Random(seed)
        self.ox, self.oy = 1500.0, 1500.0
        self.obstacles = [
            # неподвижные «мебель»
            dict(kind="circle", cx=4200.0, cy=3000.0, r=420.0),
            dict(kind="circle", cx=2600.0, cy=3600.0, r=260.0),
            dict(kind="box", x0=900.0, y0=2900.0, x1=1500.0, y1=3900.0),
        ]
        self.mover = dict(cx=3000.0, cy=2200.0, r=300.0)

    def cast(self, ang_deg: float) -> float:
        th = math.radians(ang_deg)
        dx, dy = math.sin(th), -math.cos(th)      # 0° = вверх (-y)
        best = 1e9
        # стены прямоугольника
        if abs(dx) > 1e-9:
            for x in (0.0, self.w):
                t = (x - self.ox) / dx
                y = self.oy + t * dy
                if t > 0 and 0 <= y <= self.h:
                    best = min(best, t)
        if abs(dy) > 1e-9:
            for y in (0.0, self.h):
                t = (y - self.oy) / dy
                x = self.ox + t * dx
                if t > 0 and 0 <= x <= self.w:
                    best = min(best, t)
        # круги
        circles = [o for o in self.obstacles if o["kind"] == "circle"]
        circles.append(self.mover)
        for o in circles:
            cx, cy, r = o["cx"], o["cy"], o["r"]
            px, py = self.ox - cx, self.oy - cy
            b = px * dx + py * dy
            c = px * px + py * py - r * r
            disc = b * b - c
            if disc <= 0:
                continue
            t = -b - math.sqrt(disc)
            if t > 0:
                best = min(best, t)
        for o in self.obstacles:
            if o["kind"] != "box":
                continue
            x0, y0, x1, y1 = o["x0"], o["y0"], o["x1"], o["y1"]
            if abs(dx) > 1e-9:
                for x in (x0, x1):
                    t = (x - self.ox) / dx
                    y = self.oy + t * dy
                    if t > 0 and y0 <= y <= y1:
                        best = min(best, t)
            if abs(dy) > 1e-9:
                for y in (y0, y1):
                    t = (y - self.oy) / dy
                    x = self.ox + t * dx
                    if t > 0 and x0 <= x <= x1:
                        best = min(best, t)
        return best

    def spin(self, t: float):
        a = t * 0.35
        self.mover["cx"] = 3000.0 + 1500.0 * math.cos(a)
        self.mover["cy"] = 2200.0 + 1100.0 * math.sin(a * 1.3)

    def reading(self, i: int, t: float, noise: float):
        """-> (distance_mm, strength, flags)"""
        d = self.cast(float(i))
        m = self.rng.gauss(0.0, noise)
        d = d + m
        if d > 5500 or d >= 1e8:
            return (0x35, 0x0000, 1)          # invalid data
        if d < 150:
            return (int(max(15, d)), self.rng.randint(40, 90), 2)
        strength = int(clamp(1600.0 - d * 0.16 + self.rng.gauss(0, 60), 40, 2400))
        flags = 2 if d > 4200 else 0
        return (int(max(15, d)), strength, flags)


def clamp(v, a, b):
    return max(a, min(b, v))


# ------------------------------------------------------------------ лидар
class FakeLidar:
    def __init__(self, master_fd: int, slave_name: str, rpm: float, noise: float):
        self.fd = master_fd
        self.slave = slave_name
        self.rpm = rpm
        self.noise = noise
        self.scene = Scene()
        self.stop = threading.Event()
        self.console = False
        self.rev = 0
        self.bytes_sent = 0
        self.lock = threading.Lock()
        self._line = bytearray()

    # --- запись ---
    def write(self, data: bytes):
        try:
            os.write(self.fd, data)
            self.bytes_sent += len(data)
        except BlockingIOError:
            pass                    # сервер не читает — просто теряем кадры
        except OSError:
            self.stop.set()

    # --- генерация ---
    def packet(self, idx: int, t: float, speed_raw: int) -> bytes:
        pkt = bytearray(22)
        pkt[0] = 0xFA
        pkt[1] = 0xA0 + idx
        pkt[2] = speed_raw & 0xFF
        pkt[3] = (speed_raw >> 8) & 0xFF
        for k in range(4):
            i = (idx * 4 + k) % POINTS_PER_REV
            dist, strength, flags = self.scene.reading(i, t, self.noise)
            off = 4 + 4 * k
            pkt[off] = dist & 0xFF
            hi = (dist >> 8) & 0x3F
            if flags & 1:
                hi |= 0x80
            elif flags & 2:
                hi |= 0x40
            pkt[off + 1] = hi
            pkt[off + 2] = strength & 0xFF
            pkt[off + 3] = (strength >> 8) & 0xFF
        cs = checksum(bytes(pkt[:20]))
        pkt[20] = cs & 0xFF
        pkt[21] = (cs >> 8) & 0xFF
        return bytes(pkt)

    def stream(self):
        speed_raw = int(round(self.rpm * 64))
        # 1 оборот = 90 пакетов; период оборота = 60/rpm c
        rev_period = 60.0 / max(self.rpm, 1.0)
        pkt_period = rev_period / PACKETS_PER_REV
        next_t = time.monotonic()
        while not self.stop.is_set():
            if self.console:
                time.sleep(0.01)
                next_t = time.monotonic()
                continue
            now = time.monotonic()
            if now < next_t:
                time.sleep(min(0.004, next_t - now))
                continue
            t = now
            self.scene.spin(t)
            jitter = self.rpm + self.scene.rng.gauss(0, 0.6)
            speed = int(round(jitter * 64))
            self.write(self.packet(0, t, speed))
            for idx in range(1, PACKETS_PER_REV):
                if self.console:            # вход в консоль останавливает поток
                    break
                time.sleep(pkt_period)
                self.write(self.packet(idx, time.monotonic(), speed))
            self.rev += 1
            next_t += rev_period
            if next_t < time.monotonic() - rev_period:
                next_t = time.monotonic()

    # --- консоль LDS ---
    def reply(self, text: str):
        self.write((text.replace("\n", "\r\n") + "SUCCEEDED\r\n").encode())

    def handle_command(self, line: str):
        cmd = line.strip()
        low = cmd.lower()
        print(f"[fake] console: {cmd!r}", flush=True)
        if not cmd:
            self.write(b"#\r\n")
        elif low.startswith("getversion") or low in ("getv", "getvers"):
            self.reply(VERSION_TEXT)
        elif low.startswith("help"):
            self.reply(HELP_TEXT)
        elif low.startswith("rps"):
            self.reply(f"RPS {self.rpm/60.0:.2f} ({self.rpm:.0f} RPM)")
        elif low.startswith("timing"):
            self.reply("Timing ok: loop 2.2 ms, packet 2.18 ms, rev 200 ms")
        elif low.startswith("testencoder"):
            self.reply("TestEncoder: 360 edges, ok")
        elif low.startswith("getcal"):
            self.reply("GetCal A 9.6 B -0.006 C 0.001 LPT 1 LFL 1 LFT 1 LFH 1 "
                       "IMX 0.9 IB 0.0 LPI 0 LCH 1 LPD 1 ANG 0")
        elif low.startswith("log"):
            self.reply("Log: 0 faults, 0 reboots, 12 h uptime")
        elif low.startswith("spin"):
            self.reply("Spin: motor is host-driven (fake)")
        elif low.startswith("savecal") or low.startswith("setcal"):
            self.reply("OK (fake: калибровка не сохраняется)")
        else:
            self.reply(f"Cmd not recognized: {cmd}")
        self.write(b"# ")

    def read_console(self):
        while not self.stop.is_set():
            try:
                r, _, _ = select.select([self.fd], [], [], 0.2)
            except (OSError, ValueError):
                break
            if not r:
                continue
            try:
                data = os.read(self.fd, 256)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not data:
                continue
            for b in data:
                if b == 0x1B:
                    if self.console:
                        self.console = False
                        self.write(b"\r\n# exit console, resume stream\r\n")
                        print("[fake] console: exit", flush=True)
                    else:
                        self.console = True
                        self._line.clear()
                        self.write(b"\r\n# ")
                        print("[fake] console: enter", flush=True)
                elif not self.console:
                    continue
                elif b in (0x0A, 0x0D):
                    self.handle_command(self._line.decode("ascii", "replace"))
                    self._line.clear()
                elif 32 <= b < 127:
                    self._line.append(b)
                    self.write(bytes([b]))          # локальное эхо


def main():
    ap = argparse.ArgumentParser(description="PTY-эмулятор лидара Neato XV-11")
    ap.add_argument("--rpm", type=float, default=300.0)
    ap.add_argument("--noise", type=float, default=8.0, help="шум дистанции, мм")
    ap.add_argument("--port-file", default=str(DATA / "fake_port.txt"))
    args = ap.parse_args()

    master, slave = os.openpty()
    slave_name = os.ttyname(slave)
    tty.setraw(slave)
    os.set_blocking(master, False)
    os.set_blocking(slave, False)
    # чтобы master не «зависал» при отсутствии читателя
    attrs = termios.tcgetattr(slave)
    termios.tcsetattr(slave, termios.TCSANOW, attrs)

    lidar = FakeLidar(master, slave_name, args.rpm, args.noise)
    Path(args.port_file).write_text(slave_name, encoding="utf-8")
    print(f"[fake] лидар на {slave_name} (master fd {master})", flush=True)
    print(f"[fake] rpm {args.rpm:.0f}, шум {args.noise:.0f} мм, путь сохранён в {args.port_file}",
          flush=True)
    print(f"[fake] подключить: curl -X POST localhost:8091/api/connect "
          f"-d '{{\"port\":\"{slave_name}\"}}' -H 'Content-Type: application/json'",
          flush=True)

    def on_signal(*_):
        lidar.stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    th_console = threading.Thread(target=lidar.read_console, daemon=True)
    th_console.start()
    th_stream = threading.Thread(target=lidar.stream, daemon=True)
    th_stream.start()

    t0 = time.time()
    try:
        while not lidar.stop.is_set():
            time.sleep(2.0)
            el = time.time() - t0
            print(f"[fake] {el:6.1f} c · оборотов {lidar.rev} · "
                  f"отправлено {lidar.bytes_sent/1024:.1f} КБ · "
                  f"{'консоль' if lidar.console else 'поток'}", flush=True)
    finally:
        lidar.stop.set()
        try:
            os.close(master)
            os.close(slave)
        except OSError:
            pass
        print("[fake] остановлен", flush=True)


if __name__ == "__main__":
    main()
