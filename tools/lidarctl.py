#!/usr/bin/env python3
"""CLI к супервизору лидара: всё через HTTP, без прямого доступа к порту.

    ./venv/bin/python tools/lidarctl.py ports
    ./venv/bin/python tools/lidarctl.py permit --port /dev/ttyUSB1 --note cli
    ./venv/bin/python tools/lidarctl.py connect            # возьмёт порт из permit
    ./venv/bin/python tools/lidarctl.py status
    ./venv/bin/python tools/lidarctl.py live
    ./venv/bin/python tools/lidarctl.py dump --seconds 10 --out data/cli_scan.csv
    ./venv/bin/python tools/lidarctl.py version
    ./venv/bin/python tools/lidarctl.py console Help
    ./venv/bin/python tools/lidarctl.py motor on --mode rts
    ./venv/bin/python tools/lidarctl.py probe /dev/ttyUSB0
    ./venv/bin/python tools/lidarctl.py disconnect

Токен разрешения хранится в data/.token.json, чтобы команды шли подряд.
Это тот же путь, которым пользуется веб-интерфейс, — только из консоли.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data" / ".token.json"
BASE = "http://127.0.0.1:8091"


def call(method: str, path: str, body: dict | None = None, timeout: float = 20.0):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            detail = json.loads(raw).get("detail")
        except Exception:
            detail = raw.decode(errors="replace")[:300]
        return {"ok": False, "status": e.code, "detail": detail}
    except Exception as e:
        return {"ok": False, "detail": f"супервизор недоступен: {e}"}


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(d: dict):
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(d, indent=2), encoding="utf-8")


def need_token() -> tuple[str, str]:
    s = load_state()
    if s.get("token"):
        return s["token"], s.get("port", "")
    print("нет разрешения: сначала tools/lidarctl.py permit --port /dev/ttyUSB1",
          file=sys.stderr)
    raise SystemExit(2)


def cmd_ports(args):
    d = call("GET", "/api/ports")
    ports = d.get("ports") or []
    if args.json:
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return
    print(f"{'порт':<16} {'VID:PID':<10} {'есть':<5} описание")
    for p in ports:
        vid = f"{p['vid']}:{p['pid']}" if p.get("vid") else ""
        print(f"{p['device']:<16} {vid:<10} "
              f"{'да' if p.get('exists') else 'нет':<5} "
              f"{p.get('description') or p.get('product') or p.get('vendor_name') or ''}")
    print(f"\nпредлагается: {d.get('suggested')}")


def cmd_permit(args):
    r = call("POST", "/api/permit", {"port": args.port, "note": args.note,
                                     "ttl": args.ttl})
    if r.get("token"):
        save_state({"token": r["token"], "port": r["port"]})
        print(f"разрешение на {r['port']} до {r['expires_at']}")
        print(f"token: {r['token']}  (сохранён в {STATE.relative_to(ROOT)})")
    else:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        raise SystemExit(1)


def cmd_connect(args):
    s = load_state()
    token, port = (args.token or s.get("token")), (args.port or s.get("port"))
    if args.port and not args.token:
        r = call("POST", "/api/permit", {"port": args.port, "note": "cli", "ttl": 3600})
        if not r.get("token"):
            print(json.dumps(r, ensure_ascii=False, indent=2))
            raise SystemExit(1)
        token, port = r["token"], r["port"]
        save_state({"token": token, "port": port})
    if not token or not port:
        print("нужен порт: --port /dev/ttyUSB1 (или сначала permit)", file=sys.stderr)
        raise SystemExit(2)
    body = {"port": port, "token": token}
    if args.baud:
        body["baud"] = args.baud
    r = call("POST", "/api/connect", body)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    if not r.get("ok"):
        raise SystemExit(1)


def cmd_disconnect(args):
    token, _ = need_token()
    print(json.dumps(call("POST", "/api/disconnect", {"token": token}),
                     ensure_ascii=False, indent=2))


def cmd_status(args):
    d = call("GET", "/api/status")
    if args.json:
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return
    sup = d.get("supervisor") or {}
    print(f"супервизор: pid {sup.get('pid')} :{sup.get('port')} "
          f"uptime {sup.get('uptime')} с")
    st = d.get("link")
    if d.get("connected") and st:
        print(f"лидар: {st['port']} baud {st['baud']}  состояние: {st['state']}")
        print(f"  rpm {st['rpm']} (среднее {st['rpm_avg']}), "
              f"пакетов/с {st['packets_per_sec']}, сканов/с {st['scan_hz']}")
        print(f"  ошибки CRC {st['crc_errors']} ({st['crc_rate']}%), "
              f"лучей {st['valid_points']}/360, "
              f"дистанции {st['min_mm']}..{st['max_mm']} мм")
        if st.get("error"):
            print(f"  ошибка: {st['error']}")
    else:
        print("лидар: не подключён")
    gui = d.get("gui") or {}
    print(f"веб-интерфейс: {gui.get('url')} — "
          f"{'работает' if gui.get('running') else 'остановлен'}")
    for p in d.get("permits") or []:
        print(f"разрешение: {p['port']} ({p['note']}) ещё {p['expires_in']} с")


def _fmt_scan(scan: dict) -> str:
    d = scan.get("d") or []
    valid = [x for x in d if x > 0]
    if not valid:
        return "лучей нет"
    return (f"seq {scan.get('seq')} · rpm {scan.get('rpm')} · "
            f"лучей {len(valid)}/360 · {min(valid)}..{max(valid)} мм")


def cmd_live(args):
    d = call("GET", "/api/live?since=0")
    if args.json:
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return
    if not d.get("connected"):
        print("лидар не подключён")
        return
    print(_fmt_scan(d.get("scan") or {}))
    print(f"готовых сканов в кольце: {len(d.get('ready') or [])}")
    if args.full:
        scan = d.get("scan") or {}
        for i in range(0, 360, 12):
            row = " ".join(f"{scan['d'][j]:5d}" for j in range(i, min(i + 12, 360)))
            print(f"{i:3d}° {row}")


def cmd_dump(args):
    """Собрать сканы в CSV через /api/live?since= — без прямого доступа к порту."""
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    since = 0
    rows = scans = 0
    t_end = time.time() + args.seconds
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("t,seq,rpm,angle_deg,distance_mm,strength,flags\n")
        while time.time() < t_end:
            d = call("GET", f"/api/live?since={since}")
            if not d.get("connected"):
                print("лидар не подключён", file=sys.stderr)
                raise SystemExit(1)
            for sc in d.get("ready") or []:
                since = max(since, sc["seq"])
                for i in range(360):
                    fh.write(f"{sc['ts']},{sc['seq']},{sc['rpm']},{i},"
                             f"{sc['d'][i]},{sc['q'][i]},{sc['f'][i]}\n")
                rows += 360
                scans += 1
            time.sleep(0.05)
    print(f"записано {scans} сканов, {rows} строк → {out}")


def cmd_version(args):
    token, _ = need_token()
    r = call("GET", f"/api/console/version?token={token}", timeout=30)
    print(r.get("reply") or r.get("detail") or "")
    if r.get("stream_resumed") is False:
        print("\n[!] поток не возобновился — попробуйте disconnect/connect "
              "или передёрнуть питание", file=sys.stderr)


def cmd_console(args):
    token, _ = need_token()
    r = call("POST", "/api/console", {"command": " ".join(args.command),
                                      "token": token}, timeout=30)
    print(r.get("reply") or r.get("detail") or "")
    if r.get("stream_resumed") is False:
        print("\n[!] поток не возобновился — см. выше", file=sys.stderr)


def cmd_motor(args):
    token, _ = need_token()
    body = {"token": token}
    if args.mode:
        body["mode"] = args.mode
    if args.action in ("on", "off"):
        body["on"] = args.action == "on"
    print(json.dumps(call("POST", "/api/motor", body), ensure_ascii=False, indent=2))


def cmd_probe(args):
    print(json.dumps(call("POST", "/api/probe",
                          {"device": args.device, "baud": args.baud, "seconds": args.seconds},
                          timeout=30), ensure_ascii=False, indent=2))


def cmd_audit(args):
    d = call("GET", f"/api/audit?n={args.n}")
    for r in d.get("items") or []:
        ok = "OK " if r.get("ok") else ("ERR" if r.get("ok") is False else "   ")
        print(f"{r.get('ts')} {ok} {r.get('kind'):<10} {r.get('action'):<12} "
              f"{(r.get('detail') or '')[:120]}")


def main():
    global BASE
    ap = argparse.ArgumentParser(description="CLI к супервизору лидара Neato")
    ap.add_argument("--server", default=BASE, help="адрес супервизора")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("ports", help="список последовательных портов")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ports)

    p = sub.add_parser("permit", help="получить разрешение на порт")
    p.add_argument("--port", required=True)
    p.add_argument("--note", default="cli")
    p.add_argument("--ttl", type=int, default=3600)
    p.set_defaults(fn=cmd_permit)

    p = sub.add_parser("connect", help="подключиться к лидару")
    p.add_argument("--port")
    p.add_argument("--baud", type=int)
    p.add_argument("--token")
    p.set_defaults(fn=cmd_connect)

    p = sub.add_parser("disconnect", help="отключиться")
    p.set_defaults(fn=cmd_disconnect)

    p = sub.add_parser("status", help="состояние")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("live", help="текущий скан")
    p.add_argument("--json", action="store_true")
    p.add_argument("--full", action="store_true", help="напечатать все 360 лучей")
    p.set_defaults(fn=cmd_live)

    p = sub.add_parser("dump", help="записать сканы в CSV")
    p.add_argument("--seconds", type=float, default=5.0)
    p.add_argument("--out", default="data/cli_scan.csv")
    p.set_defaults(fn=cmd_dump)

    p = sub.add_parser("version", help="GetVersion через консоль LDS")
    p.set_defaults(fn=cmd_version)

    p = sub.add_parser("console", help="команда в консоль LDS")
    p.add_argument("command", nargs="+")
    p.set_defaults(fn=cmd_console)

    p = sub.add_parser("motor", help="питание мотора линиями rts/dtr")
    p.add_argument("action", choices=["on", "off", "status"])
    p.add_argument("--mode", choices=["none", "rts", "dtr", "both"])
    p.set_defaults(fn=cmd_motor)

    p = sub.add_parser("probe", help="проверить, что на порту")
    p.add_argument("device")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--seconds", type=float, default=1.5)
    p.set_defaults(fn=cmd_probe)

    p = sub.add_parser("audit", help="журнал операций")
    p.add_argument("--n", type=int, default=30)
    p.set_defaults(fn=cmd_audit)

    args = ap.parse_args()
    BASE = args.server.rstrip("/")
    args.fn(args)


if __name__ == "__main__":
    main()
