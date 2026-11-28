#!/usr/bin/env python3
"""Супервизор лидара Neato: единственный владелец последовательного порта.

Зачем нужен супервизор
----------------------
* Порт /dev/ttyUSB* открывается ровно одним процессом (TIOCEXCL) — иначе
  данные «рвутся» и понять, кто виноват, невозможно.
* Все действия с железом (подключение, мотор, консоль LDS, настройки)
  разрешаются явным «разрешением» (permit) и пишутся в logs/audit.log.
  Разрешение выдаётся по HTTP, т.е. управлять лидаром можно из curl,
  не имея доступа к устройству напрямую:

      TOKEN=$(curl -s -X POST localhost:8091/api/permit \
              -H 'Content-Type: application/json' \
              -d '{"port":"/dev/ttyUSB1","note":"cli"}' | jq -r .token)
      curl -s -X POST localhost:8091/api/connect \
              -H 'Content-Type: application/json' \
              -d "{\"port\":\"/dev/ttyUSB1\",\"token\":\"$TOKEN\"}"
      curl -s localhost:8091/api/live?since=0 | head -c 300

* Супервизор поднимает и сторожит графический веб-сервер (server/app.py,
  :8092), как это сделано в Py_motor_controller.

Запуск:
    ./venv/bin/python supervisor/supervisor.py            # http://127.0.0.1:8091
    ./venv/bin/python supervisor/supervisor.py --serial /dev/ttyUSB1
    ./venv/bin/python supervisor/supervisor.py --no-permit     # без разрешений
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse

HERE = Path(__file__).resolve().parent          # Neato_lidar/supervisor
ROOT = HERE.parent                              # Neato_lidar
sys.path.insert(0, str(ROOT))

from server.lidar_link import (                 # noqa: E402
    BAUDRATE, CONSOLE_COMMANDS, ERROR_CODES, LidarLink, LinkError,
    Settings, port_catalog, suggest_port,
)

LOGS = ROOT / "logs"
DATA = ROOT / "data"
LOGS.mkdir(exist_ok=True)
DATA.mkdir(exist_ok=True)
AUDIT = LOGS / "audit.log"
SUP_LOG = LOGS / "supervisor.log"
GUI_LOG = LOGS / "gui.log"
SETTINGS_FILE = DATA / "settings.json"
VENV_PY = ROOT / "venv" / "bin" / "python"
GUI_MODULE = "server.app"

ARGS = None
_start_ts = time.time()

# --- железо ----------------------------------------------------------------
settings = Settings()
link: LidarLink | None = None
link_lock = threading.RLock()

# --- разрешения ------------------------------------------------------------
permits: dict[str, dict] = {}       # port -> permit
permit_lock = threading.Lock()

# --- журналы ---------------------------------------------------------------
_text_log: list[dict] = []
_log_lock = threading.Lock()


def log_event(kind: str, action: str, detail: str, ok: bool | None = None):
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "unix": round(time.time(), 3),
        "kind": kind,
        "action": action,
        "detail": detail,
        "ok": ok,
    }
    line = json.dumps(rec, ensure_ascii=False)
    try:
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    with _log_lock:
        _text_log.append(rec)
        if len(_text_log) > 500:
            del _text_log[:-500]
    return rec


def read_log(n: int = 100) -> list[dict]:
    try:
        with open(AUDIT, "r", encoding="utf-8") as f:
            lines = f.readlines()[-n:]
    except Exception:
        return list(_text_log[-n:])
    out = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


# ------------------------------------------------------------- настройки
def load_settings() -> None:
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    settings.update(raw)
    log_event("supervisor", "settings", json.dumps(settings.as_dict(), ensure_ascii=False))


def save_settings() -> None:
    try:
        SETTINGS_FILE.write_text(
            json.dumps(settings.as_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8")
    except Exception as e:
        log_event("supervisor", "save-settings", str(e), ok=False)


# ------------------------------------------------------------- разрешения
def _permit_active(p: dict | None) -> bool:
    return bool(p) and p["expires"] > time.time()


def issue_permit(port: str, note: str = "", ttl: int = 3600) -> dict:
    port = (port or "").strip()
    if not port:
        raise HTTPException(400, "не указан порт")
    ttl = max(30, min(86400, int(ttl or 3600)))
    token = secrets.token_hex(8)
    with permit_lock:
        old = permits.get(port)
        permits[port] = {
            "token": token,
            "port": port,
            "note": (note or "")[:120],
            "created": time.time(),
            "expires": time.time() + ttl,
            "hits": 0,
        }
    log_event("permit", "issue",
              f"{port} ttl={ttl}s note={note!r}" + (" (заменено прежнее)" if old else ""),
              ok=True)
    p = permits[port]
    return {"ok": True, "token": token, "port": port,
            "expires_at": time.strftime("%H:%M:%S", time.localtime(p["expires"])),
            "ttl": ttl}


def revoke_permit(port: str | None = None, token: str | None = None) -> dict:
    with permit_lock:
        gone = []
        for pt, p in list(permits.items()):
            if (port and pt == port) or (token and p["token"] == token):
                gone.append(pt)
                permits.pop(pt, None)
    for pt in gone:
        log_event("permit", "revoke", pt, ok=True)
    return {"ok": True, "revoked": gone}


def need_permit(token: str | None, port: str | None = None) -> dict | None:
    """Проверка разрешения. Возвращает permit или None, если режим выключен."""
    if ARGS is not None and getattr(ARGS, "no_permit", False):
        return None
    if not token:
        raise HTTPException(403, "нужно разрешение: POST /api/permit "
                                 '{"port": "...", "note": "..."} -> token')
    with permit_lock:
        if port:
            p = permits.get(port)
        else:
            p = next((x for x in permits.values() if x["token"] == token), None)
        if p is None or p["token"] != token:
            raise HTTPException(403, "разрешение не найдено (порт другой или отозвано)")
        if not _permit_active(p):
            permits.pop(p["port"], None)
            raise HTTPException(403, "разрешение истекло — получите новое")
        p["hits"] += 1
        return p


def permits_view() -> list[dict]:
    now = time.time()
    with permit_lock:
        return [{
            "port": p["port"], "note": p["note"],
            "token": p["token"][:4] + "…" + p["token"][-2:],
            "expires_in": max(0, int(p["expires"] - now)),
            "hits": p["hits"], "active": p["expires"] > now,
        } for p in permits.values()]


# ------------------------------------------------------------- GUI-процесс
_gui_proc: subprocess.Popen | None = None
_gui_lock = threading.Lock()


def _port_busy(port: int) -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _gui_alive() -> bool:
    return _gui_proc is not None and _gui_proc.poll() is None


def start_gui() -> dict:
    global _gui_proc
    with _gui_lock:
        if _gui_alive():
            return {"ok": True, "detail": f"уже работает (pid {_gui_proc.pid})"}
        if _port_busy(ARGS.gui_port):
            log_event("gui", "external", f":{ARGS.gui_port} занят извне", ok=None)
            return {"ok": True, "detail": f"веб-интерфейс уже слушает :{ARGS.gui_port}"}
        if not VENV_PY.exists():
            return {"ok": False, "detail": f"нет {VENV_PY}"}
        args = [str(VENV_PY), "-m", GUI_MODULE,
                "--port", str(ARGS.gui_port),
                "--supervisor", f"http://127.0.0.1:{ARGS.port}"]
        logf = open(GUI_LOG, "a", encoding="utf-8")
        try:
            _gui_proc = subprocess.Popen(args, cwd=str(ROOT), stdout=logf,
                                         stderr=subprocess.STDOUT,
                                         start_new_session=True)
        except Exception as e:
            log_event("gui", "start", str(e), ok=False)
            return {"ok": False, "detail": str(e)}
        time.sleep(1.2)
        alive = _gui_alive()
        log_event("gui", "start",
                  f"pid={_gui_proc.pid} :{ARGS.gui_port} alive={alive}", ok=alive)
        return {"ok": alive,
                "detail": f"pid {_gui_proc.pid}, http://127.0.0.1:{ARGS.gui_port}"
                          + ("" if alive else " (упал, см. logs/gui.log)")}


def stop_gui() -> dict:
    global _gui_proc
    with _gui_lock:
        if not _gui_alive():
            _gui_proc = None
            return {"ok": True, "detail": "не запущен"}
        pid = _gui_proc.pid
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            try:
                _gui_proc.terminate()
            except Exception:
                pass
        try:
            _gui_proc.wait(timeout=5)
        except Exception:
            try:
                _gui_proc.kill()
            except Exception:
                pass
        _gui_proc = None
        log_event("gui", "stop", f"pid={pid}", ok=True)
        return {"ok": True, "detail": f"остановлен (pid {pid})"}


def restart_gui() -> dict:
    stop_gui()
    time.sleep(0.6)
    return start_gui()


# ------------------------------------------------------------- HTTP API
app = FastAPI(title="Neato LIDAR supervisor")


@app.get("/api/health")
def api_health():
    return {"ok": True, "pid": os.getpid()}


@app.get("/api/status")
def api_status():
    with link_lock:
        st = link.stats() if link else None
    ports = port_catalog()
    return {
        "supervisor": {
            "pid": os.getpid(),
            "port": ARGS.port,
            "host": ARGS.host,
            "uptime": round(time.time() - _start_ts, 1),
            "permit_required": not ARGS.no_permit,
        },
        "link": st,
        "connected": bool(link and link.connected),
        "gui": {
            "running": _gui_alive() or _port_busy(ARGS.gui_port),
            "pid": _gui_proc.pid if _gui_alive() else None,
            "url": f"http://127.0.0.1:{ARGS.gui_port}",
        },
        "ports": ports,
        "permits": permits_view(),
        "settings": settings.as_dict(),
        "audit": str(AUDIT),
    }


@app.get("/api/ports")
def api_ports():
    ports = port_catalog()
    preferred = None
    if ARGS and ARGS.serial not in (None, "auto", "none", ""):
        preferred = ARGS.serial
    if not preferred:
        preferred = settings.default_port or None
    return {"ports": ports, "suggested": suggest_port(ports, preferred)}


@app.post("/api/probe")
def api_probe(body: dict = None):
    body = body or {}
    device = str(body.get("device") or "")
    baud = int(body.get("baud") or settings.baud)
    if link and link.connected and device == link.port:
        raise HTTPException(409, "порт сейчас занят супервизором")
    try:
        res = LidarLink.probe(device, baud, float(body.get("seconds") or 1.5))
    except LinkError as e:
        res = {"ok": False, "detail": str(e), "device": device}
    log_event("port", "probe", f"{device} baud={baud} -> "
              f"{res.get('verdict') or res.get('detail')}", ok=res.get("ok"))
    return res


@app.get("/api/live")
def api_live(since: int = Query(0, ge=0)):
    if not link or not link.connected:
        return {"connected": False, "stats": None, "scan": None, "ready": []}
    snap = link.snapshot(since)
    ready = snap["ready"][-4:]
    return {
        "connected": True,
        "stats": link.stats(),
        "scan": snap["scan"],
        "ready": ready,
        "settings": settings.as_dict(),
    }


@app.get("/api/permit")
def api_permit_list():
    return {"permits": permits_view(),
            "required": not ARGS.no_permit}


@app.post("/api/permit")
def api_permit(body: dict = None):
    body = body or {}
    return issue_permit(str(body.get("port") or ""),
                        str(body.get("note") or ""),
                        int(body.get("ttl") or 3600))


@app.post("/api/permit/revoke")
def api_permit_revoke(body: dict = None):
    body = body or {}
    return revoke_permit(port=body.get("port"), token=body.get("token"))


@app.post("/api/connect")
def api_connect(body: dict = None):
    global link
    body = body or {}
    token = body.get("token") or ""
    device = str(body.get("port") or "").strip()
    if not device:
        device = suggest_port(port_catalog(), None) or ""
    if body.get("baud"):
        settings.baud = int(body["baud"])
    need_permit(token, device or None)
    with link_lock:
        if link and link.connected:
            if link.port == device:
                return {"ok": True, "detail": "уже подключён", "stats": link.stats()}
            link.close()
        link = LidarLink(device, settings)
        try:
            link.open()
        except LinkError as e:
            log_event("port", "connect", f"{device}: {e}", ok=False)
            link = None
            raise HTTPException(500, str(e)) from e
        settings.default_port = device
        save_settings()
        log_event("port", "connect", f"{device} baud={settings.baud}", ok=True)
        if settings.motor_mode != "none":
            link.set_motor()
        return {"ok": True, "detail": f"подключено: {device}", "stats": link.stats()}


@app.post("/api/disconnect")
def api_disconnect(body: dict = None):
    global link
    body = body or {}
    need_permit(body.get("token") or "",
                link.port if link and link.connected else None)
    with link_lock:
        if link:
            link.close()
        log_event("port", "disconnect", "порт освобождён", ok=True)
        link = None
    return {"ok": True, "detail": "отключено"}


@app.post("/api/motor")
def api_motor(body: dict = None):
    body = body or {}
    need_permit(body.get("token") or "",
                link.port if link and link.connected else None)
    if not (link and link.connected):
        raise HTTPException(409, "лидар не подключён")
    on = body.get("on")
    mode = body.get("mode")
    res = link.set_motor(on=None if on is None else bool(on),
                         mode=str(mode) if mode else None)
    save_settings()
    log_event("motor", "set",
              f"on={on} mode={settings.motor_mode} lines={res['lines']}",
              ok=True)
    return res


@app.post("/api/config")
def api_config(body: dict = None):
    body = body or {}
    need_permit(body.get("token") or "",
                link.port if link and link.connected else None)
    before = settings.as_dict()
    settings.update(body)
    if link and link.connected:
        link.settings.update(settings.as_dict())
        if settings.motor_mode != before.get("motor_mode"):
            link.set_motor()
    save_settings()
    log_event("config", "update",
              f"{json.dumps(before, ensure_ascii=False)} -> "
              f"{json.dumps(settings.as_dict(), ensure_ascii=False)}", ok=True)
    return {"ok": True, "settings": settings.as_dict()}


@app.get("/api/console/version")
def api_console_version(token: str = Query(""), timeout: float = Query(1.5)):
    need_permit(token, link.port if link and link.connected else None)
    if not (link and link.connected):
        raise HTTPException(409, "лидар не подключён")
    try:
        res = link.console(["GetVersion"], timeout)
    except LinkError as e:
        raise HTTPException(500, str(e)) from e
    log_event("console", "GetVersion",
              (res.get("reply") or res.get("detail") or "")[:200], ok=res.get("ok"))
    return res


@app.post("/api/console")
def api_console(body: dict = None):
    body = body or {}
    need_permit(body.get("token") or "",
                link.port if link and link.connected else None)
    if not (link and link.connected):
        raise HTTPException(409, "лидар не подключён")
    cmd = str(body.get("command") or "").strip()
    if not cmd:
        raise HTTPException(400, "пустая команда")
    try:
        res = link.console([cmd], float(body.get("timeout") or 1.5))
    except LinkError as e:
        raise HTTPException(500, str(e)) from e
    log_event("console", cmd, (res.get("reply") or res.get("detail") or "")[:200],
              ok=res.get("ok"))
    return res


@app.post("/api/raw")
def api_raw(body: dict = None):
    body = body or {}
    need_permit(body.get("token") or "",
                link.port if link and link.connected else None)
    if not (link and link.connected):
        raise HTTPException(409, "лидар не подключён")
    try:
        res = link.send_hex(str(body.get("hex") or ""))
    except (LinkError, ValueError) as e:
        raise HTTPException(400, str(e)) from e
    log_event("console", "raw", res["sent"], ok=True)
    return res


@app.get("/api/console/commands")
def api_console_commands():
    return {"commands": [{"name": n, "hint": h} for n, h in CONSOLE_COMMANDS],
            "error_codes": {hex(k): v for k, v in ERROR_CODES.items()}}


@app.get("/api/audit")
def api_audit(n: int = Query(100, ge=1, le=2000)):
    return {"items": read_log(n)}


@app.get("/api/log")
def api_log(n: int = Query(80, ge=1, le=1000)):
    with _log_lock:
        items = list(_text_log[-n:])
    return {"items": items}


@app.post("/api/gui/start")
def api_gui_start():
    return start_gui()


@app.post("/api/gui/stop")
def api_gui_stop():
    return stop_gui()


@app.post("/api/gui/restart")
def api_gui_restart():
    return restart_gui()


@app.post("/api/shutdown")
def api_shutdown():
    log_event("supervisor", "shutdown", "остановлен по API", ok=True)

    def _bye():
        time.sleep(0.3)
        stop_gui()
        with link_lock:
            if link:
                link.close()
        os._exit(0)

    threading.Timer(0.1, _bye).start()
    return {"ok": True, "detail": "супервизор и веб-интерфейс останавливаются"}


# ------------------------------------------------------------- страница
PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<title>Супервизор лидара Neato</title>
<style>
 body{margin:0;font:14px/1.45 system-ui,sans-serif;background:#0f1115;color:#e6e9ef}
 header{display:flex;align-items:center;gap:12px;padding:10px 18px;background:#171a21;
        border-bottom:1px solid #2a2f3a;position:sticky;top:0;z-index:5;flex-wrap:wrap}
 h1{font-size:15px;margin:0;font-weight:600}
 .pill{padding:3px 10px;border-radius:999px;font-size:12px;background:#2a2f3a;color:#9aa4b2}
 .ok{background:#14532d;color:#b7f7c8}.err{background:#5b1a1a;color:#f8b4b4}
 .warn{background:#5c4415;color:#ffd89b}
 main{padding:16px 18px;display:grid;gap:14px;max-width:1180px}
 .card{background:#171a21;border:1px solid #2a2f3a;border-radius:10px;padding:14px}
 .card h2{font-size:12px;margin:0 0 10px;color:#8b93a3;text-transform:uppercase;letter-spacing:.7px}
 .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
 button{padding:7px 12px;border-radius:8px;border:1px solid #2a2f3a;font:inherit;
        background:#1e222b;color:#e6e9ef;cursor:pointer}
 button:hover{border-color:#3a4150}
 button.green{background:#1d3a2f;border-color:#2f6b52;color:#bdf5dc}
 button.red{background:#3a1d1d;border-color:#6b2f2f;color:#ffd0d0}
 button.blue{background:#16283a;border-color:#2f5480;color:#cfe3ff}
 input,select{font:inherit;color:#e6e9ef;background:#1e222b;border:1px solid #2a2f3a;
              border-radius:7px;padding:6px 9px}
 table{width:100%;border-collapse:collapse;font-size:12px}
 td,th{padding:5px 8px;border-bottom:1px solid #242a33;text-align:left;vertical-align:top}
 th{color:#8b93a3;font-weight:600}
 pre{margin:8px 0 0;background:#0b0d11;border:1px solid #2a2f3a;border-radius:8px;
     padding:10px;max-height:260px;overflow:auto;font:12px/1.5 ui-monospace,monospace;
     color:#b9c2d0;white-space:pre-wrap}
 code{background:#0b0d11;padding:1px 5px;border-radius:4px;font-size:12px}
 .muted{color:#8b93a3;font-size:12px}
 a{color:#7fb2ff}
 .grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
 @media(max-width:900px){.grid2{grid-template-columns:1fr}}
</style></head><body>
<header>
  <h1>🛰 Супервизор лидара Neato</h1>
  <span id="sup" class="pill">супервизор: …</span>
  <span id="link" class="pill">лидар: …</span>
  <span id="rpm" class="pill">rpm: —</span>
  <span id="gui" class="pill">GUI: …</span>
  <span style="flex:1"></span>
  <a id="guilink" href="http://127.0.0.1:8092" target="_blank">открыть интерфейс →</a>
</header>
<main>
  <div class="card">
    <h2>Порты</h2>
    <div class="row">
      <button onclick="loadPorts()">Обновить список</button>
      <button class="blue" onclick="probe()">Проверить порт</button>
      <input id="port" style="min-width:200px" placeholder="/dev/ttyUSB1">
      <button class="green" onclick="connect()">Подключить</button>
      <button class="red" onclick="disconnect()">Отключить</button>
      <span class="muted">бауд</span><input id="baud" value="115200" style="width:90px">
    </div>
    <table style="margin-top:10px"><thead><tr><th>порт</th><th>описание</th><th>VID:PID</th><th>есть</th></tr></thead>
    <tbody id="ports"></tbody></table>
    <pre id="probeout"></pre>
  </div>

  <div class="grid2">
    <div class="card">
      <h2>Разрешения (permit)</h2>
      <div class="row">
        <input id="pnote" placeholder="кто (напр. cli)" style="width:140px">
        <input id="pttl" placeholder="ttl, с" value="3600" style="width:90px">
        <button class="green" onclick="newPermit()">Выдать</button>
      </div>
      <pre id="permitout">Токен появится здесь. Действия с портом — только с ним.</pre>
      <table style="margin-top:8px"><thead><tr><th>порт</th><th>кто</th><th>осталось</th><th>вызовов</th></tr></thead>
      <tbody id="permits"></tbody></table>
    </div>
    <div class="card">
      <h2>Веб-интерфейс</h2>
      <div class="row">
        <button class="green" onclick="act('/api/gui/start')">▶ Старт</button>
        <button onclick="act('/api/gui/restart')">↻ Рестарт</button>
        <button class="red" onclick="act('/api/gui/stop')">■ Стоп</button>
      </div>
      <pre id="out"></pre>
      <h2 style="margin-top:12px">Мотор</h2>
      <div class="row">
        <span class="muted">режим</span>
        <select id="motormode">
          <option value="none">none (мотор не управляется)</option>
          <option value="rts">rts</option>
          <option value="dtr">dtr</option>
          <option value="both">rts+dtr</option>
        </select>
        <button onclick="motor(1)">Вкл</button>
        <button onclick="motor(0)">Выкл</button>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>Журнал привилегированных операций</h2>
    <div class="row"><span class="muted" id="auditpath"></span><span style="flex:1"></span>
      <button onclick="loadAudit()">Обновить</button></div>
    <table><thead><tr><th>время</th><th>тип</th><th>действие</th><th></th><th>детали</th></tr></thead>
    <tbody id="audit"></tbody></table>
  </div>

  <div class="card">
    <h2>curl-шпаргалка</h2>
    <pre id="curl"></pre>
  </div>
</main>
<script>
const S = '/api';
let TOKEN = '';
function j(u,o){return fetch(u,o).then(async r=>{const t=await r.text();
  try{return JSON.parse(t)}catch(e){return {ok:false,detail:t.slice(0,300),status:r.status}}});}
function post(u,b){return j(u,{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(b||{})});}
async function act(u){const o=document.getElementById('out');
  o.textContent='выполняется…';const r=await post(u);
  o.textContent=(r.ok?'OK':'ОШИБКА')+': '+(r.detail||'');setTimeout(refresh,600);}
async function loadPorts(){
  const d=await j(S+'/ports');const tb=document.getElementById('ports');
  tb.innerHTML=(d.ports||[]).map(p=>`<tr onclick="document.getElementById('port').value='${p.device}'"
      style="cursor:pointer"><td>${p.device}</td><td>${p.description||p.vendor_name||''}</td>
      <td>${p.vid?p.vid+':'+p.pid:''}</td><td>${p.exists?'да':'<span style="color:#f8b4b4">нет</span>'}</td></tr>`).join('')
      || '<tr><td colspan="4" class="muted">портов не найдено</td></tr>';
  if(!document.getElementById('port').value && d.suggested) document.getElementById('port').value=d.suggested;
}
async function probe(){const d=await post(S+'/probe',{device:document.getElementById('port').value,
  baud:+document.getElementById('baud').value});
  document.getElementById('probeout').textContent=JSON.stringify(d,null,2);}
async function newPermit(){const r=await post(S+'/permit',{port:document.getElementById('port').value,
  note:document.getElementById('pnote').value||'cli',ttl:+document.getElementById('pttl').value});
  if(r.token){TOKEN=r.token;document.getElementById('permitout').textContent=
`TOKEN=${r.token}   (порт ${r.port}, до ${r.expires_at})

curl -s -X POST localhost:8091/api/connect -H "Content-Type: application/json" -d '{"port":"${r.port}","token":"${r.token}"}'

curl -s "localhost:8091/api/live?since=0" | head -c 400`;}
  else document.getElementById('permitout').textContent=JSON.stringify(r,null,2);
  loadPermits();}
async function connect(){const r=await post(S+'/connect',{port:document.getElementById('port').value,
  baud:+document.getElementById('baud').value,token:TOKEN});
  document.getElementById('out').textContent=JSON.stringify(r.ok?r:{...r},null,2);refresh();}
async function disconnect(){const r=await post(S+'/disconnect',{token:TOKEN});
  document.getElementById('out').textContent=JSON.stringify(r,null,2);refresh();}
async function motor(on){const r=await post(S+'/motor',{on:on,
  mode:document.getElementById('motormode').value,token:TOKEN});
  document.getElementById('out').textContent=JSON.stringify(r,null,2);refresh();}
async function loadPermits(){const d=await j(S+'/permit');
  document.getElementById('permits').innerHTML=(d.permits||[]).map(p=>
    `<tr><td>${p.port}</td><td>${p.note}</td><td>${p.expires_in} с</td><td>${p.hits}</td></tr>`).join('')
    || '<tr><td colspan="4" class="muted">активных разрешений нет</td></tr>';}
async function loadAudit(){const d=await j(S+'/audit?n=80');
  document.getElementById('audit').innerHTML=(d.items||[]).reverse().map(r=>{
    const ok=r.ok===true?'✅':r.ok===false?'❌':'•';
    return `<tr><td>${r.ts||''}</td><td>${r.kind||''}</td><td>${r.action||''}</td>
      <td>${ok}</td><td>${(r.detail||'').slice(0,160)}</td></tr>`;}).join('');}
async function refresh(){
  const d=await j(S+'/status');
  const sup=document.getElementById('sup'), lk=document.getElementById('link'),
        rp=document.getElementById('rpm'), gu=document.getElementById('gui');
  if(d.supervisor){sup.textContent='● супервизор (pid '+d.supervisor.pid+')';sup.className='pill ok';}
  else {sup.textContent='○ супервизор не отвечает';sup.className='pill err';return;}
  if(d.connected&&d.link){
    lk.textContent='● '+d.link.port+' — '+d.link.state;lk.className='pill ok';
    rp.textContent='rpm '+d.link.rpm+' · пакеты/с '+d.link.packets_per_sec+
      ' · ошибки '+d.link.crc_errors;
    rp.className='pill '+(d.link.state==='streaming'?'ok':'warn');
  } else {lk.textContent='○ лидар не подключён';lk.className='pill err';
          rp.textContent='rpm: —';rp.className='pill';}
  gu.textContent=d.gui.running?('● GUI :'+d.gui.url.split(':').pop()):'○ GUI остановлен';
  gu.className='pill '+(d.gui.running?'ok':'err');
  document.getElementById('auditpath').textContent=d.audit;
  if(d.settings&&document.getElementById('motormode').dataset.init!=='1'){
    document.getElementById('motormode').value=d.settings.motor_mode||'none';
    document.getElementById('motormode').dataset.init='1';}
}
document.getElementById('curl').textContent=
`# 1. получить разрешение
TOKEN=$(curl -s -X POST localhost:8091/api/permit -H 'Content-Type: application/json' \\
  -d '{"port":"/dev/ttyUSB1","note":"cli","ttl":3600}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')

# 2. подключиться к порту
curl -s -X POST localhost:8091/api/connect -H 'Content-Type: application/json' \\
  -d "{\\"port\\":\\"/dev/ttyUSB1\\",\\"baud\\":115200,\\"token\\":\\"$TOKEN\\"}"

# 3. данные скана (360 лучей)
curl -s "localhost:8091/api/live?since=0" | head -c 400

# 4. версия лидара через консоль LDS
curl -s "localhost:8091/api/console/version?token=$TOKEN"

# 5. журнал
curl -s localhost:8091/api/audit?n=20`;
loadPorts();loadPermits();loadAudit();refresh();
setInterval(refresh,3000);setInterval(loadAudit,5000);
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
def page():
    return HTMLResponse(PAGE, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------- main
def main():
    global ARGS, link
    p = argparse.ArgumentParser(description="Супервизор лидара Neato")
    p.add_argument("--port", type=int, default=8091, help="HTTP-порт супервизора")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--gui-port", type=int, default=8092)
    p.add_argument("--serial", default="none",
                   help="auto | none | /dev/ttyUSB1 — подключиться сразу при старте")
    p.add_argument("--baud", type=int, default=BAUDRATE)
    p.add_argument("--default-port", default="",
                   help="порт, который предлагается в браузере по умолчанию")
    p.add_argument("--no-permit", action="store_true",
                   help="не требовать разрешений (только для отладки)")
    p.add_argument("--no-gui", action="store_true", help="не поднимать веб-интерфейс")
    ARGS = p.parse_args()
    settings.baud = ARGS.baud
    load_settings()
    if ARGS.baud:
        settings.baud = ARGS.baud
    if ARGS.default_port:
        settings.default_port = ARGS.default_port

    log_event("supervisor", "start",
              f"pid={os.getpid()} :{ARGS.port} serial={ARGS.serial} "
              f"permit_required={not ARGS.no_permit}", ok=True)

    if ARGS.serial not in (None, "auto", "none", ""):
        try:
            link = LidarLink(ARGS.serial, settings)
            link.open()
            settings.default_port = ARGS.serial
            save_settings()
            log_event("port", "connect", f"{ARGS.serial} (при старте)", ok=True)
        except LinkError as e:
            link = None
            log_event("port", "connect", f"{ARGS.serial}: {e}", ok=False)

    if not ARGS.no_gui:
        threading.Thread(target=start_gui, name="gui-autostart", daemon=True).start()

    print(f"супервизор лидара: http://{ARGS.host}:{ARGS.port}")
    print(f"веб-интерфейс:     http://127.0.0.1:{ARGS.gui_port}")
    uvicorn.run(app, host=ARGS.host, port=ARGS.port, log_level="warning")


if __name__ == "__main__":
    main()
