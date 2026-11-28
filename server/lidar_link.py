#!/usr/bin/env python3
"""Драйвер лидара Neato (Piccolo LDS): XV-11 / XV-12 / XV-15 / Botvac.

Протокол (прошивки LDS v2.4 и v2.6, через USB-UART переходник):
    115200 8N1, 3.3 В TTL (в переходнике должен быть уровень 3.3 В!)
    Пакет 22 байта:  FA | index(0xA0..0xF9) | speed_L speed_H | 4 x 4 байта | crc_L crc_H
    index-0xA0 — номер пакета 0..89, в пакете 4 луча => полный оборот 360 лучей.
    speed — скорость вращения в 1/64 об/мин (little endian).
    Луч: byte0 = дистанция 7:0, byte1 = <invalid:7> <weak:6> <dist 13:8>,
          byte2..3 = сила отражения 16 бит.
    CRC — 15-битная сумма по первым 20 байтам (см. checksum()).

Важно про мотор: в XV-11 мотор лидара — отдельный 2-контактный разъём,
которым управляет хост (ШИМ 3.3..12 В). Через USB-UART переходник мотора
обычно нет, лидар либо питается от отдельного источника, либо адаптер
включает питание мотора линией RTS/DTR. Оба варианта поддержаны:
    motor_mode = "none" | "rts" | "dtr" | "both"
Скорость вращения при этом не регулируется — только включение/выключение
питания. Реальная скорость видна в телеметрии (rpm из пакетов).
"""

from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

PACKET_LEN = 22
PACKETS_PER_REV = 90
POINTS_PER_REV = 360
BAUDRATE = 115200
MIN_RPM = 180.0          # ниже — прошивка LDS не выдаёт данные
MAX_RPM = 349.0          # выше — не успевает UART
NOMINAL_RPM = 300.0

# Команды консоли LDS (по ESC = 0x1B отдаёт приглашение '#')
CONSOLE_COMMANDS = [
    ("GetVersion", "версия прошивки, серийник, калибровка"),
    ("Help", "список команд LDS"),
    ("Spin", "вращение (диагностика)"),
    ("RPS", "обороты в секунду"),
    ("Timing", "тайминги"),
    ("Pac", "параметры пакета"),
    ("TestEncoder", "проверка энкодера"),
    ("Log", "журнал LDS"),
    ("GetCal", "прочитать калибровку (A B C LPT ... ANG)"),
    ("SaveCal", "сохранить калибровку во флеш"),
]

ERROR_CODES = {
    0x02: "нет отражения",
    0x03: "нет отражения",
    0x21: "луч перекрыт (стойка крышки)",
    0x25: "слабое отражение",
    0x35: "нет сигнала",
    0x50: "вне диапазона",
}


class LinkError(RuntimeError):
    """Ошибка связи с лидаром (открытие порта, I/O, протокол)."""


# --------------------------------------------------------------------- CRC
def checksum(data: bytes) -> int:
    """15-битная контрольная сумма первых 20 байт пакета."""
    chk32 = 0
    for i in range(10):
        chk32 = (chk32 << 1) + (data[2 * i] | (data[2 * i + 1] << 8))
    return ((chk32 & 0x7FFF) + (chk32 >> 15)) & 0x7FFF


@dataclass
class Packet:
    index: int          # 0..89
    speed_raw: int      # 1/64 об/мин
    readings: list      # [(dist_mm, strength, flags)] x4, flags: 1=invalid, 2=weak


def parse_packet(pkt: bytes) -> Packet:
    idx = pkt[1] - 0xA0
    speed = pkt[2] | (pkt[3] << 8)
    readings = []
    for k in range(4):
        off = 4 + 4 * k
        dist = pkt[off] | ((pkt[off + 1] & 0x3F) << 8)
        flags = 0
        if pkt[off + 1] & 0x80:
            flags |= 1
        elif pkt[off + 1] & 0x40:
            flags |= 2
        strength = pkt[off + 2] | (pkt[off + 3] << 8)
        readings.append((dist, strength, flags))
    return Packet(idx, speed, readings)


class PacketParser:
    """Потоковый разборщик: на вход байты, на выход годные пакеты."""

    MAX_BUF = 1 << 16

    def __init__(self):
        self.buf = bytearray()
        self.packets = 0            # всего годных пакетов
        self.crc_errors = 0         # пакетов с битой CRC
        self.sync_drops = 0         # выброшенных байт до синхронизации
        self.bytes = 0              # прочитано байт

    def reset(self):
        self.buf.clear()
        self.packets = 0
        self.crc_errors = 0
        self.sync_drops = 0
        self.bytes = 0

    def feed(self, data: bytes) -> list[Packet]:
        self.buf += data
        self.bytes += len(data)
        if len(self.buf) > self.MAX_BUF:
            self.sync_drops += len(self.buf)
            self.buf.clear()
        out: list[Packet] = []
        b = self.buf
        while True:
            i = b.find(0xFA)
            if i < 0:
                self.sync_drops += len(b)
                b.clear()
                break
            if i:
                self.sync_drops += i
                del b[:i]
            if len(b) < 2:
                break
            if not 0xA0 <= b[1] <= 0xF9:
                self.sync_drops += 1
                del b[:1]
                continue
            if len(b) < PACKET_LEN:
                break
            pkt = bytes(b[:PACKET_LEN])
            if checksum(pkt[:20]) != (pkt[20] | (pkt[21] << 8)):
                self.crc_errors += 1
                del b[:1]          # ищем следующий 0xFA
                continue
            del b[:PACKET_LEN]
            self.packets += 1
            out.append(parse_packet(pkt))
        return out


# ------------------------------------------------------------- порты и USB
KNOWN_VIDS = {
    "10c4": "Silicon Labs CP210x",
    "0403": "FTDI",
    "1a86": "WCH CH340/CH341",
    "067b": "Prolific PL2303",
    "2341": "Arduino",
    "0483": "STMicroelectronics",
    "239a": "Adafruit",
}


def validate_device(device: str) -> str:
    """Пропускаем только настоящие последовательные устройства."""
    dev = (device or "").strip()
    if not re.fullmatch(r"/dev/(tty[A-Za-z0-9_.-]+|serial/by-id/[A-Za-z0-9_.:+@-]+|pts/\d+)", dev):
        raise LinkError(f"недопустимый путь к порту: {dev!r}")
    return dev


def usb_info_for(tty_name: str) -> dict:
    """idVendor/idProduct/product/manufacturer из sysfs (работает без узла /dev)."""
    base = Path(f"/sys/class/tty/{tty_name}/device")
    try:
        p = Path(os.path.realpath(base))
    except OSError:
        return {}
    info: dict = {}
    for _ in range(4):
        p = p.parent
        if (p / "idVendor").exists():
            for key, fn in (("vid", "idVendor"), ("pid", "idProduct"),
                            ("product", "product"), ("manufacturer", "manufacturer"),
                            ("usb_serial", "serial")):
                f = p / fn
                try:
                    info[key] = f.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    pass
            info["usb_path"] = p.name
            drv = p / "driver"
            try:
                if drv.exists():
                    info["driver"] = os.path.basename(os.path.realpath(drv))
            except OSError:
                pass
            break
    return info


def port_catalog() -> list[dict]:
    """Список последовательных портов: pyserial + sysfs + /dev/serial/by-id.

    sysfs нужен, чтобы список был осмысленным даже там, где узлы /dev
    недоступны (контейнер/песочница) — тогда exists=False.
    """
    found: dict[str, dict] = {}

    def add(dev: str, source: str, **kw):
        d = found.setdefault(dev, {"device": dev, "sources": []})
        if source not in d["sources"]:
            d["sources"].append(source)
        for k, v in kw.items():
            if v:
                d[k] = v

    try:
        from serial.tools import list_ports
        for p in list_ports.comports():
            add(p.device, "pyserial",
                description=p.description or "",
                hwid=p.hwid or "",
                vid=f"{p.vid:04x}" if p.vid else None,
                pid=f"{p.pid:04x}" if p.pid else None)
    except Exception:
        pass

    for pattern in ("/sys/class/tty/ttyUSB*", "/sys/class/tty/ttyACM*",
                    "/sys/class/tty/ttyAMA*"):
        for path in sorted(glob.glob(pattern)):
            name = os.path.basename(path)
            info = usb_info_for(name)
            add(f"/dev/{name}", "sysfs", **info)

    # порт эмулятора (tools/demo.sh) — чтобы демо работало и из браузера
    demo_file = Path(__file__).resolve().parent.parent / "data" / "fake_port.txt"
    try:
        demo_dev = demo_file.read_text(encoding="utf-8").strip()
    except OSError:
        demo_dev = ""
    if demo_dev and os.path.exists(demo_dev):
        add(demo_dev, "demo", description="эмулятор лидара (tools/demo.sh)",
            vendor_name="DEMO", kind="demo")

    for link in sorted(glob.glob("/dev/serial/by-id/*")):
        try:
            real = os.path.realpath(link)
        except OSError:
            continue
        add(real, "by-id", by_id=os.path.basename(link))

    ports = []
    for dev, d in sorted(found.items()):
        name = os.path.basename(dev)
        # отсекаем виртуальные /dev/ttyS* без USB-признаков — они только мешают
        if name.startswith("ttyS") and not d.get("vid"):
            continue
        d.setdefault("description", "")
        d.setdefault("vid", None)
        d.setdefault("pid", None)
        if not d.get("vendor_name"):
            d["vendor_name"] = KNOWN_VIDS.get((d.get("vid") or "").lower(), "")
        d["exists"] = os.path.exists(dev)
        d["readable"] = os.access(dev, os.R_OK | os.W_OK) if d["exists"] else False
        if "kind" not in d:
            d["kind"] = ("usb-uart" if d.get("vid")
                         else ("uart" if name.startswith("tty") else "?"))
        ports.append(d)
    return ports


def suggest_port(ports: list[dict], preferred: str | None = None) -> str | None:
    """Приоритет: явно заданный порт -> ttyUSB -> ttyACM -> первый в списке."""
    names = [p["device"] for p in ports]
    if preferred and preferred in names:
        return preferred
    for prefix in ("/dev/ttyUSB", "/dev/ttyACM"):
        for p in ports:
            if p["device"].startswith(prefix):
                return p["device"]
    return names[0] if names else None


# --------------------------------------------------------------------- link
@dataclass
class Settings:
    baud: int = BAUDRATE
    default_port: str = "/dev/ttyUSB1"   # порт, предлагаемый в браузере
    angle_offset_deg: float = 0.0
    motor_mode: str = "none"        # none | rts | dtr | both
    target_rpm: float = NOMINAL_RPM
    exclusive: bool = True

    def as_dict(self) -> dict:
        return dict(self.__dict__)

    def update(self, data: dict) -> dict:
        for k in ("baud", "angle_offset_deg", "motor_mode", "target_rpm",
                  "exclusive", "default_port"):
            if k in data and data[k] is not None:
                setattr(self, k, data[k])
        self.baud = int(self.baud)
        self.angle_offset_deg = float(self.angle_offset_deg) % 360.0
        self.target_rpm = max(0.0, min(400.0, float(self.target_rpm)))
        if self.motor_mode not in ("none", "rts", "dtr", "both"):
            self.motor_mode = "none"
        return self.as_dict()


class LidarLink:
    """Один лидар на один порт. Читает поток в отдельном потоке."""

    def __init__(self, port: str | None = None, settings: Settings | None = None):
        self.settings = settings or Settings()
        self.port = port
        self._ser = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._io = threading.Lock()          # доступ к self._ser (одна операция)
        self._lock = threading.RLock()       # данные + статистика
        self._parser = PacketParser()

        # текущий «ковёр»: значения живут до перезаписи следующим оборотом
        self._d = [-1] * POINTS_PER_REV
        self._q = [0] * POINTS_PER_REV
        self._f = [0] * POINTS_PER_REV
        self._seq = 0                        # номер завершённого оборота
        self._ready: list[dict] = []         # завершённые обороты (для записи)
        self._sweep = -1                     # последний принятый луч
        self._filled = 0                     # лучей в текущем обороте
        self._rev_start = 0.0

        self._rpm = 0.0
        self._rpm_avg = 0.0
        self._last_pkt_ts = 0.0
        self._scan_ts = 0.0
        self._scan_hz = 0.0
        self._pps = 0.0                      # пакетов в секунду
        self._last_rate_calc = 0.0
        self._rate_packets = 0
        self._min_mm = 0
        self._max_mm = 0
        self._motor_on = False
        self._lines = {"rts": False, "dtr": False}
        self._last_error: str | None = None
        self._opened_at = 0.0

    # ------------------------------------------------------------- свойство
    @property
    def connected(self) -> bool:
        return self._ser is not None and self._ser.is_open

    def _serial(self):
        if not self.connected:
            raise LinkError("лидар не подключён")
        return self._ser

    # ---------------------------------------------------------- открытие/закрытие
    def open(self) -> dict:
        import serial
        if self.connected:
            return {"ok": True, "detail": "уже открыт"}
        dev = validate_device(self.port or "")
        try:
            ser = serial.Serial()
            ser.port = dev
            ser.baudrate = int(self.settings.baud)
            ser.bytesize = serial.EIGHTBITS
            ser.parity = serial.PARITY_NONE
            ser.stopbits = serial.STOPBITS_ONE
            ser.timeout = 0.08
            ser.write_timeout = 1.0
            ser.xonxoff = ser.rtscts = ser.dsrdtr = False
            try:
                ser.exclusive = bool(self.settings.exclusive)
            except (AttributeError, ValueError):
                pass
            ser.open()
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            low = msg.lower()
            if "permission" in low:
                msg += " — нет прав на порт (sudo usermod -aG dialout $USER, затем перелогиниться)"
            elif "busy" in low or "lock" in low:
                msg += " — порт занят другим процессом"
            elif "no such file" in low:
                msg += (" — узла нет в этой среде (сервер запущен в песочнице?) "
                        "или переходник отключён")
            self._last_error = msg
            raise LinkError(msg) from e

        with self._lock:
            self._ser = ser
            self._parser.reset()
            self._d = [-1] * POINTS_PER_REV
            self._q = [0] * POINTS_PER_REV
            self._f = [0] * POINTS_PER_REV
            self._seq = 0
            self._ready.clear()
            self._sweep = -1
            self._filled = 0
            self._rpm = self._rpm_avg = self._pps = self._scan_hz = 0.0
            self._last_pkt_ts = 0.0
            self._scan_ts = 0.0
            self._min_mm = self._max_mm = 0
            self._opened_at = time.time()
            self._last_error = None
        try:
            ser.reset_input_buffer()
        except Exception:
            pass

        self._apply_motor_lines()
        self._stop.clear()
        self._thread = threading.Thread(target=self._reader, name="lidar-reader",
                                        daemon=True)
        self._thread.start()
        return {"ok": True, "port": dev, "baud": self.settings.baud}

    def close(self) -> dict:
        self._stop.set()
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=2.0)
        self._thread = None
        with self._io:
            ser, self._ser = self._ser, None
            if ser is not None:
                try:
                    # гасим мотор, если он висит на RTS/DTR
                    try:
                        ser.setRTS(False)
                        ser.setDTR(False)
                    except Exception:
                        pass
                    ser.close()
                except Exception:
                    pass
        with self._lock:
            self._lines = {"rts": False, "dtr": False}
        return {"ok": True, "detail": "порт закрыт"}

    # ------------------------------------------------------------- мотор/линии
    def _apply_motor_lines(self):
        ser = self._ser
        if ser is None:
            return
        mode = self.settings.motor_mode
        want = {"rts": mode in ("rts", "both"), "dtr": mode in ("dtr", "both")}
        for line, value in want.items():
            try:
                if line == "rts":
                    ser.setRTS(value)
                else:
                    ser.setDTR(value)
            except Exception:
                pass
        with self._lock:
            self._lines = dict(want)
            self._motor_on = any(want.values())

    def set_motor(self, on: bool | None = None, mode: str | None = None) -> dict:
        if mode is not None and mode != self.settings.motor_mode:
            self.settings.motor_mode = mode
        if on is not None:
            self.settings.motor_mode = self.settings.motor_mode if on else "none"
        self._apply_motor_lines()
        return {"ok": True, "motor_mode": self.settings.motor_mode,
                "lines": dict(self._lines),
                "detail": ("питание мотора включено" if self._motor_on
                           else "питание мотора не управляется хостом")}

    # ------------------------------------------------------------------ чтение
    def _reader(self):
        ser = self._ser
        if ser is None:
            return
        last_pkt_seen = self._parser.packets
        while not self._stop.is_set():
            if self._paused.is_set():
                time.sleep(0.01)
                continue
            try:
                waiting = ser.in_waiting
                data = ser.read(waiting if waiting else 1)
            except Exception as e:
                with self._lock:
                    self._last_error = f"чтение: {type(e).__name__}: {e}"
                time.sleep(0.2)
                continue
            if not data:
                continue
            packets = self._parser.feed(data)
            if packets:
                self._ingest(packets, last_pkt_seen)
                last_pkt_seen = self._parser.packets
            self._update_rates()

    def _ingest(self, packets: list[Packet], _prev: int):
        now = time.monotonic()
        with self._lock:
            for p in packets:
                base = p.index * 4
                for k, (dist, strength, flags) in enumerate(p.readings):
                    i = base + k
                    if 0 <= i < POINTS_PER_REV:
                        self._d[i] = dist if not (flags & 1) else -1
                        self._q[i] = strength
                        self._f[i] = flags
                self._sweep = base + 3
                self._filled = min(POINTS_PER_REV, max(self._filled, base + 4))
                self._rpm = p.speed_raw / 64.0
                self._rpm_avg = self._rpm if self._rpm_avg == 0 else (
                    0.8 * self._rpm_avg + 0.2 * self._rpm)
                self._last_pkt_ts = now
                if p.index == 0:
                    # предыдущий оборот закончился — публикуем его копию
                    self._seq += 1
                    scan = {
                        "seq": self._seq,
                        "ts": round(time.time(), 4),
                        "rpm": round(self._rpm, 1),
                        "d": list(self._d),
                        "q": list(self._q),
                        "f": list(self._f),
                    }
                    self._ready.append(scan)
                    if len(self._ready) > 6:
                        del self._ready[:-6]
                    if self._scan_ts:
                        dt = now - self._scan_ts
                        if dt > 0:
                            hz = 1.0 / dt
                            self._scan_hz = hz if self._scan_hz == 0 else (
                                0.7 * self._scan_hz + 0.3 * hz)
                    self._scan_ts = now
                    self._filled = 4

    def _update_rates(self):
        now = time.monotonic()
        with self._lock:
            if now - self._last_rate_calc >= 0.5:
                dt = now - self._last_rate_calc if self._last_rate_calc else 0.5
                pkt = self._parser.packets
                self._pps = (pkt - self._rate_packets) / dt if dt > 0 else 0.0
                self._rate_packets = pkt
                self._last_rate_calc = now

    # ------------------------------------------------------------- телеметрия
    def stats(self) -> dict:
        now = time.monotonic()
        with self._lock:
            age = (now - self._last_pkt_ts) if self._last_pkt_ts else None
            pkt = self._parser.packets
            crc = self._parser.crc_errors
            total = pkt + crc
            dists = [self._d[i] for i in range(POINTS_PER_REV)
                     if self._d[i] > 0 and not (self._f[i] & 1)]
            valid = len(dists)
            self._min_mm = min(dists) if dists else 0
            self._max_mm = max(dists) if dists else 0
            if not self.connected:
                state = "disconnected"
            elif age is not None and age < 0.5:
                state = "streaming"
            elif age is None or age > 3.0:
                state = "silent"
            else:
                state = "stalled"
            # подсказка по скорости: выше ~315 об/мин UART 115200 не успевает,
            # и прошивка LDS отдаёт только каждый второй луч (проверено на железе)
            warning = None
            if state == "streaming":
                if self._rpm > 315:
                    warning = (f"мотор крутится {self._rpm:.0f} об/мин — UART не успевает, "
                               f"прошивка LDS теряет примерно каждый второй луч. "
                               f"Снизьте питание мотора до ~300 об/мин (180…320).")
                elif 0 < self._rpm < 180:
                    warning = (f"{self._rpm:.0f} об/мин — ниже порога 180, "
                               f"прошивка LDS почти не отдаёт данные.")
            return {
                "state": state,
                "port": self.port,
                "baud": self.settings.baud,
                "rpm": round(self._rpm, 1),
                "rpm_avg": round(self._rpm_avg, 1),
                "target_rpm": self.settings.target_rpm,
                "packets": pkt,
                "packets_per_sec": round(self._pps, 1),
                "crc_errors": crc,
                "crc_rate": round(100.0 * crc / total, 2) if total else 0.0,
                "sync_drops": self._parser.sync_drops,
                "bytes": self._parser.bytes,
                "scans": self._seq,
                "scan_hz": round(self._scan_hz, 2),
                "filled": self._filled,
                "valid_points": valid,
                "min_mm": self._min_mm,
                "max_mm": self._max_mm,
                "last_packet_age": round(age, 2) if age is not None else None,
                "uptime": round(time.time() - self._opened_at, 1) if self.connected else 0,
                "motor_on": self._motor_on,
                "motor_mode": self.settings.motor_mode,
                "lines": dict(self._lines),
                "error": self._last_error,
                "warning": warning,
                "angle_offset_deg": self.settings.angle_offset_deg,
            }

    def snapshot(self, since: int = 0) -> dict:
        """Текущий «ковёр» скана + последние завершённые обороты.

        Готовые сканы не «выгребаются»: их может читать и веб-интерфейс,
        и внешний клиент через curl. Кольцо ограничено 6 оборотами.
        """
        with self._lock:
            scan = {
                "seq": self._seq,
                "ts": round(time.time(), 4),
                "rpm": round(self._rpm, 1),
                "sweep": self._sweep,
                "filled": self._filled,
                "d": list(self._d),
                "q": list(self._q),
                "f": list(self._f),
            }
            ready = [s for s in self._ready if s["seq"] > since]
        return {"scan": scan, "ready": ready}

    # ------------------------------------------------------------- консоль LDS
    def _read_window(self, seconds: float, split: float = 0.25):
        """Читать фиксированное время; вернуть (все байты, байты после split).

        Разделение нужно, чтобы отличить настоящую консоль (поток встал,
        в «хвосте» окна тишина) от «глухой» прошивки (поток продолжается).
        """
        ser = self._serial()
        buf = bytearray()
        late = 0
        t0 = time.monotonic()
        while True:
            el = time.monotonic() - t0
            if el >= seconds:
                break
            chunk = ser.read(1)
            if chunk:
                buf += chunk
                if el >= split:
                    late += 1
        return bytes(buf), late

    def _read_until(self, stop, timeout: float) -> bytes:
        ser = self._serial()
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = ser.read(1)
            if chunk:
                buf += chunk
                if stop(buf):
                    break
        return bytes(buf)

    @staticmethod
    def _clean(raw: bytes) -> str:
        out = []
        for b in raw:
            if 32 <= b < 127 or b in (9, 10, 13):
                out.append(chr(b))
            elif b == 0xFA:
                out.append("")
        return "".join(out).replace("\r", "")

    def console(self, commands, timeout: float = 1.5) -> dict:
        """Вход в отладочную консоль LDS по ESC, выполнение команд, выход.

        Вход в консоль останавливает поток пакетов, поэтому сначала драйвер
        проверяет, что поток действительно встал и пришло приглашение '#'.
        Если поток продолжает идти — значит на этой прошивке LDS консоль
        недоступна; команды НЕ отправляются (чтобы не сыпать байтами в поток).

        Выход — тоже ESC, поведение прошивок разное, поэтому после выхода
        драйвер проверяет, возобновился ли поток, и при необходимости
        повторяет ESC (до 3 раз). Итог виден в полях prompt / stream_resumed.
        """
        if not self.connected:
            raise LinkError("лидар не подключён")
        if isinstance(commands, str):
            commands = [commands]
        pkt_before = self._parser.packets
        text: list[str] = []
        error: str | None = None
        prompt = False

        with self._io:
            self._paused.set()
            time.sleep(0.20)                 # даём читающему потоку отпустить порт
            try:
                ser = self._serial()
                ser.reset_input_buffer()
                ser.write(b"\x1b")
                # читаем фиксированное время: у настоящей консоли ответ
                # короткий (
# ), у «глухой» прошивки валом идёт поток
                banner, late = self._read_window(0.6)
                # консоль есть, если пришло приглашение и поток реально встал
                prompt = (b"#" in banner) and late <= 2
                if not prompt:
                    text.append("")
                else:
                    banner_txt = self._clean(banner)
                    cut = banner_txt.find("#")
                    text.append(banner_txt[cut:] if cut >= 0 else banner_txt)
                    for cmd in commands[:6]:
                        cmd = (cmd or "").strip()
                        if not cmd or len(cmd) > 64 or not re.fullmatch(
                                r"[A-Za-z0-9 _.:+-]+", cmd):
                            continue
                        try:
                            ser.reset_input_buffer()   # выкинуть остатки потока
                        except Exception:
                            pass
                        ser.write(cmd.encode("ascii") + b"\r\n")
                        chunk = self._read_until(
                            lambda b: b"SUCCEEDED" in b or b"OK" in b or b"#" in b,
                            timeout)
                        text.append(self._clean(chunk))
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
            finally:
                self._paused.clear()

        # ждём, что поток возобновился. Отсчёт ведём уже после снятия паузы:
        # иначе «пакеты пришли» ложно срабатывает на остатках буфера.
        time.sleep(0.25)
        baseline = max(pkt_before, self._parser.packets)
        resumed = False
        for _ in range(4):
            if self._parser.packets > baseline:
                resumed = True
                break
            try:
                with self._io:
                    self._serial().write(b"\x1b")
            except Exception:
                break
            time.sleep(0.35)
        if not resumed and self._parser.packets > baseline:
            resumed = True

        reply = "\n".join(t for t in text if t)
        if not prompt:
            return {
                "ok": False,
                "prompt": False,
                "stream_resumed": True,
                "reply": "",
                "commands": commands,
                "detail": ("лидар не перешёл в консоль: поток данных не "
                           "остановился. Похоже, на этой прошивке LDS "
                           "отладочная консоль недоступна — команды не "
                           "отправлялись. Версия/калибровка видны только "
                           "через прошивку робота."),
            }
        out = {"ok": error is None, "prompt": True, "reply": reply,
               "commands": commands, "stream_resumed": bool(resumed)}
        if error:
            out["detail"] = error
        return out

    def send_hex(self, hexstr: str) -> dict:
        """Отправить произвольные байты (например 'A0 00') — эксперименты."""
        if not self.connected:
            raise LinkError("лидар не подключён")
        raw = bytes.fromhex(re.sub(r"[^0-9A-Fa-f]", "", hexstr or ""))
        if not raw or len(raw) > 32:
            raise LinkError("нужно 1..32 байта в hex")
        with self._io:
            self._serial().write(raw)
        return {"ok": True, "sent": raw.hex(" ").upper()}

    # ------------------------------------------------------------------ проба
    @staticmethod
    def probe(device: str, baud: int = BAUDRATE, seconds: float = 1.5) -> dict:
        """Посмотреть, что выдаёт порт: пусто / мусор / корректный XV11."""
        import serial
        dev = validate_device(device)
        seconds = max(0.3, min(5.0, float(seconds)))
        try:
            ser = serial.Serial(dev, int(baud), timeout=0.05, exclusive=True)
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            if "permission" in msg.lower():
                msg += " — нет прав (группа dialout?)"
            return {"ok": False, "device": dev, "detail": msg}
        parser = PacketParser()
        raw = bytearray()
        try:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                data = ser.read(ser.in_waiting or 1)
                if data:
                    raw += data
                    parser.feed(data)
        finally:
            try:
                ser.close()
            except Exception:
                pass
        text = "".join(chr(b) if 32 <= b < 127 or b in (10, 13) else "." for b in raw[:400])
        verdict = "silent"
        if parser.packets >= 5:
            verdict = "xv11"
        elif raw:
            verdict = "data"
        return {
            "ok": True,
            "device": dev,
            "verdict": verdict,
            "bytes": len(raw),
            "packets": parser.packets,
            "crc_errors": parser.crc_errors,
            "rpm": round(parser.packets and 0 or 0, 1),
            "ascii": text.strip(),
            "detail": {"silent": "тишина: лидар не вращается / не тот порт / не тот baud",
                       "data": "есть байты, но это не пакеты XV11 (baud? другой протокол?)",
                       "xv11": "похоже на Neato LDS: валидные пакеты 22 байта"}[verdict],
        }
