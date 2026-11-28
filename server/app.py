#!/usr/bin/env python3
"""Графический веб-сервер лидара Neato (:8092).

Сам порт НЕ открывает — это делает супервизор (:8091). Здесь только:
  * страница визуализации и настройки,
  * поток данных в браузер по SSE (/api/stream),
  * прокси команд к супервизору (подключение, мотор, консоль LDS),
  * запись сканов в CSV и снимков в PNG (data/).

Запуск (обычно поднимает супервизор):
    ./venv/bin/python -m server.app --port 8092 --supervisor http://127.0.0.1:8091
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = ROOT / "data"
SHOTS = DATA / "shots"
DATA.mkdir(exist_ok=True)
SHOTS.mkdir(exist_ok=True)

INDEX = HERE / "static" / "index.html"
ARGS = None

POLL_HZ = 40.0          # опрос супервизора
POLL_MIN_INTERVAL = 1.0 / POLL_HZ


# --------------------------------------------------------------- HTTP-клиент
class SupervisorError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class Supervisor:
    """Минимальный клиент супервизора (urllib, без внешних зависимостей)."""

    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def _request(self, method: str, path: str, body: dict | None = None,
                 timeout: float = 10.0) -> dict:
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                detail = json.loads(raw).get("detail") or raw.decode()[:300]
            except Exception:
                detail = raw.decode(errors="replace")[:300] or str(e)
            raise SupervisorError(e.code, detail) from e
        except Exception as e:
            raise SupervisorError(502, f"супервизор недоступен: {type(e).__name__}: {e}") from e
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return {"ok": True, "raw": raw.decode(errors="replace")[:500]}

    def get(self, path: str, timeout: float = 5.0) -> dict:
        return self._request("GET", path, None, timeout)

    def post(self, path: str, body: dict | None = None, timeout: float = 15.0) -> dict:
        return self._request("POST", path, body or {}, timeout)


SUP: Supervisor


# ------------------------------------------------------------- разрешение
class Permit:
    """GUI получает разрешение на порт автоматически и продлевает его."""

    def __init__(self):
        self.lock = threading.Lock()
        self.token: str | None = None
        self.port: str | None = None
        self.expires: float = 0.0

    def ensure(self, port: str, force: bool = False) -> str | None:
        with self.lock:
            if (not force and self.token and self.port == port
                    and time.time() < self.expires - 20):
                return self.token
            try:
                r = SUP.post("/api/permit", {"port": port, "note": "gui", "ttl": 3600})
            except SupervisorError:
                return None
            if r.get("token"):
                self.token, self.port = r["token"], port
                self.expires = time.time() + float(r.get("ttl") or 3600)
            return self.token

    def forget(self):
        with self.lock:
            self.token = None


PERMIT = Permit()


# ------------------------------------------------------------- запись сканов
class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.fh = None
        self.path: Path | None = None
        self.rows = 0
        self.scans = 0
        self.t0 = 0.0
        self.angle_offset = 0.0

    def start(self, name: str = "") -> dict:
        with self.lock:
            if self.fh:
                return {"ok": False, "detail": "запись уже идёт", "file": str(self.path)}
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", name or "")[:60]
            if not name:
                name = time.strftime("scan_%Y%m%d_%H%M%S")
            if not name.endswith(".csv"):
                name += ".csv"
            self.path = DATA / name
            self.fh = open(self.path, "w", encoding="utf-8")
            self.fh.write("t,seq,rpm,angle_deg,distance_mm,strength,flags\n")
            self.rows = self.scans = 0
            self.t0 = time.time()
            return {"ok": True, "file": str(self.path), "recording": True}

    def offer(self, scan: dict) -> None:
        with self.lock:
            if not self.fh:
                return
            off = self.angle_offset
            d, q, f = scan.get("d") or [], scan.get("q") or [], scan.get("f") or []
            ts, seq, rpm = scan.get("ts", 0.0), scan.get("seq", 0), scan.get("rpm", 0.0)
            lines = []
            for i in range(min(360, len(d))):
                ang = (i + off) % 360.0
                dist = d[i]
                lines.append(f"{ts},{seq},{rpm},{ang:.1f},{dist},{q[i] if i < len(q) else 0},"
                             f"{f[i] if i < len(f) else 0}\n")
            self.fh.writelines(lines)
            self.rows += len(lines)
            self.scans += 1
            if self.scans % 5 == 0:
                self.fh.flush()

    def stop(self) -> dict:
        with self.lock:
            if not self.fh:
                return {"ok": False, "detail": "запись не идёт"}
            self.fh.flush()
            self.fh.close()
            self.fh = None
            return {"ok": True, "file": str(self.path), "rows": self.rows,
                    "scans": self.scans,
                    "seconds": round(time.time() - self.t0, 1), "recording": False}

    def status(self) -> dict:
        with self.lock:
            return {"recording": self.fh is not None,
                    "file": str(self.path) if self.path else None,
                    "rows": self.rows, "scans": self.scans,
                    "seconds": round(time.time() - self.t0, 1) if self.fh else 0}


RECORDER = Recorder()


# ------------------------------------------------------------- поток в браузер
class Hub:
    """Опрос супервизора в отдельном потоке + рассылка подписчикам SSE."""

    def __init__(self, sup: Supervisor, hz: float = POLL_HZ):
        self.sup = sup
        self.interval = 1.0 / hz
        self.subs: set[asyncio.Queue] = set()
        self.latest: dict = {"connected": False}
        self.since = 0
        self.error: str | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lock = threading.Lock()

    def start(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self._thread = threading.Thread(target=self._run, name="sup-poller", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _publish(self, payload: dict):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _run(self):
        consecutive_errors = 0
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                data = self.sup.get(f"/api/live?since={self.since}", timeout=3.0)
                consecutive_errors = 0
                self.error = None
                for sc in data.get("ready") or []:
                    self.since = max(self.since, int(sc.get("seq") or 0))
                    RECORDER.offer(sc)
                if data.get("settings"):
                    RECORDER.angle_offset = float(
                        data["settings"].get("angle_offset_deg") or 0.0)
                if not data.get("connected"):
                    self.since = 0
                data.pop("ready", None)
                data["t"] = round(time.time(), 3)
                with self.lock:
                    self.latest = data
                if self.loop and not self.loop.is_closed():
                    self.loop.call_soon_threadsafe(self._publish, data)
            except SupervisorError as e:
                consecutive_errors += 1
                self.error = e.detail
                if consecutive_errors in (1, 10) or consecutive_errors % 100 == 0:
                    payload = {"connected": False, "error": e.detail, "t": time.time(),
                               "supervisor": False}
                    with self.lock:
                        self.latest = payload
                    if self.loop and not self.loop.is_closed():
                        self.loop.call_soon_threadsafe(self._publish, payload)
            spent = time.monotonic() - t0
            time.sleep(max(0.0, self.interval - spent))


HUB: Hub


# ------------------------------------------------------------- приложение
def make_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        HUB.start(asyncio.get_running_loop())
        yield
        HUB.stop()

    app = FastAPI(title="Neato LIDAR web", lifespan=lifespan)

    async def to_thread(fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    async def _guard(coro):
        try:
            return await coro
        except SupervisorError as e:
            raise HTTPException(e.status, e.detail) from e

    def guard(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except SupervisorError as e:
            raise HTTPException(e.status if e.status >= 400 else 502, e.detail) from e

    def current_port() -> str:
        try:
            st = (HUB.latest or {}).get("stats") or {}
            return str(st.get("port") or PERMIT.port or "")
        except Exception:
            return str(PERMIT.port or "")

    def token_for_current() -> str | None:
        port = current_port()
        if not port:
            return None
        return PERMIT.ensure(port)

    async def cmd(path: str, body: dict | None, timeout: float = 15.0) -> dict:
        """Команда супервизору с автоматическим обновлением разрешения."""
        body = dict(body or {})
        body["token"] = token_for_current()
        try:
            return await to_thread(SUP.post, path, body, timeout)
        except SupervisorError as e:
            if e.status != 403:
                raise
            port = current_port()
            body["token"] = PERMIT.ensure(port, force=True) if port else None
            return await to_thread(SUP.post, path, body, timeout)

    # ---------- страница ----------
    @app.get("/", response_class=HTMLResponse)
    async def index():
        if not INDEX.exists():
            return HTMLResponse("<h1>index.html не найден</h1>", status_code=500)
        return HTMLResponse(INDEX.read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store, must-revalidate"})

    @app.get("/favicon.ico")
    async def favicon():
        return HTMLResponse("", status_code=204)

    # ---------- данные ----------
    @app.get("/api/stream")
    async def stream(request: Request):
        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        HUB.subs.add(q)
        with HUB.lock:
            latest = HUB.latest

        async def gen():
            try:
                yield f"data: {json.dumps({'hello': True, 'live': latest})}\n\n"
                last_ping = time.monotonic()
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        payload = await asyncio.wait_for(q.get(), timeout=10.0)
                        yield f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                    if time.monotonic() - last_ping > 15:
                        last_ping = time.monotonic()
            finally:
                HUB.subs.discard(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "Connection": "keep-alive",
                                          "X-Accel-Buffering": "no"})

    @app.get("/api/live")
    async def live():
        with HUB.lock:
            return HUB.latest

    @app.get("/api/raw")
    async def raw_live(since: int = Query(0, ge=0)):
        return await to_thread(SUP.get, f"/api/live?since={since}")

    # ---------- служебное ----------
    @app.get("/api/status")
    async def api_status():
        try:
            st = await to_thread(SUP.get, "/api/status")
        except SupervisorError as e:
            return {"supervisor": None, "connected": False, "error": e.detail}
        st["hub"] = {"error": HUB.error, "poll_hz": POLL_HZ,
                     "subscribers": len(HUB.subs)}
        st["record"] = RECORDER.status()
        return st

    @app.get("/api/ports")
    async def api_ports():
        return guard(SUP.get, "/api/ports")

    @app.post("/api/probe")
    async def api_probe(body: dict = None):
        return guard(SUP.post, "/api/probe", body or {})

    # ---------- команды к лидару ----------
    @app.post("/api/connect")
    async def api_connect(body: dict = None):
        body = dict(body or {})
        port = str(body.get("port") or "")
        body["token"] = PERMIT.ensure(port, force=True)
        try:
            r = await to_thread(SUP.post, "/api/connect", body)
        except SupervisorError as e:
            if e.status == 403:
                body["token"] = PERMIT.ensure(port, force=True)
                r = await to_thread(SUP.post, "/api/connect", body)
            else:
                raise HTTPException(e.status, e.detail) from e
        return r

    @app.post("/api/disconnect")
    async def api_disconnect(body: dict = None):
        body = dict(body or {})
        body["token"] = PERMIT.token
        try:
            r = await to_thread(SUP.post, "/api/disconnect", body)
        except SupervisorError as e:
            if e.status == 403:
                PERMIT.forget()
                r = {"ok": True, "detail": "уже отключено"}
            else:
                raise HTTPException(e.status, e.detail) from e
        return r

    @app.post("/api/motor")
    async def api_motor(body: dict = None):
        return await _guard(cmd("/api/motor", body))

    @app.post("/api/config")
    async def api_config(body: dict = None):
        return await _guard(cmd("/api/config", body))

    @app.post("/api/console")
    async def api_console(body: dict = None):
        return await _guard(cmd("/api/console", body, 25.0))

    @app.get("/api/console/version")
    async def api_version():
        tok = token_for_current() or ""
        try:
            return await to_thread(SUP.get, f"/api/console/version?token={tok}", 25.0)
        except SupervisorError as e:
            if e.status != 403:
                raise HTTPException(e.status, e.detail) from e
            port = current_port()
            tok = PERMIT.ensure(port, force=True) if port else ""
            return await to_thread(SUP.get, f"/api/console/version?token={tok}", 25.0)

    @app.get("/api/console/commands")
    async def api_console_commands():
        return guard(SUP.get, "/api/console/commands")

    @app.post("/api/raw")
    async def api_raw(body: dict = None):
        return await _guard(cmd("/api/raw", body))

    @app.get("/api/audit")
    async def api_audit(n: int = Query(60, ge=1, le=500)):
        return guard(SUP.get, f"/api/audit?n={n}")

    # ---------- запись ----------
    @app.post("/api/record/start")
    async def rec_start(body: dict = None):
        body = body or {}
        return RECORDER.start(str(body.get("name") or ""))

    @app.post("/api/record/stop")
    async def rec_stop():
        return RECORDER.stop()

    @app.get("/api/record/status")
    async def rec_status():
        return RECORDER.status()

    @app.get("/api/records")
    async def records():
        items = []
        for p in sorted(list(DATA.glob("*.csv")) + list(SHOTS.glob("*.png")),
                        key=lambda x: x.stat().st_mtime, reverse=True)[:60]:
            st = p.stat()
            items.append({"name": p.name, "dir": "data" if p.parent == DATA else "shots",
                          "size": st.st_size,
                          "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                                 time.localtime(st.st_mtime))})
        return {"items": items}

    @app.get("/api/download")
    async def download(name: str = Query(...), dir: str = Query("data")):
        safe = os.path.basename(name)
        if safe != name or not safe:
            raise HTTPException(400, "недопустимое имя файла")
        path = (SHOTS if dir == "shots" else DATA) / safe
        if not path.exists() or not path.is_file():
            raise HTTPException(404, "нет такого файла")
        return FileResponse(path, filename=safe)

    @app.post("/api/snapshot")
    async def snapshot(body: dict = None):
        body = body or {}
        data_url = str(body.get("image") or "")
        m = re.match(r"data:image/png;base64,(.+)$", data_url, re.S)
        if not m:
            raise HTTPException(400, "ожидается PNG data-url")
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(body.get("name") or ""))[:60]
        if not name:
            name = time.strftime("shot_%Y%m%d_%H%M%S")
        if not name.endswith(".png"):
            name += ".png"
        raw = base64.b64decode(m.group(1))
        if len(raw) > 12 * 1024 * 1024:
            raise HTTPException(413, "слишком большой снимок")
        path = SHOTS / name
        path.write_bytes(raw)
        return {"ok": True, "file": str(path), "name": name, "size": len(raw)}

    @app.post("/api/settings")
    async def api_settings(body: dict = None):
        return guard(SUP.post, "/api/config", body or {})

    return app


def main():
    global ARGS, SUP, HUB
    p = argparse.ArgumentParser(description="Веб-интерфейс лидара Neato")
    p.add_argument("--port", type=int, default=8092)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--supervisor", default="http://127.0.0.1:8091")
    p.add_argument("--hz", type=float, default=POLL_HZ)
    ARGS = p.parse_args()

    SUP = Supervisor(ARGS.supervisor)
    HUB = Hub(SUP, max(5.0, min(60.0, ARGS.hz)))
    app = make_app()
    print(f"веб-интерфейс лидара: http://{ARGS.host}:{ARGS.port}")
    print(f"супервизор:            {ARGS.supervisor}")
    uvicorn.run(app, host=ARGS.host, port=ARGS.port, log_level="warning")


if __name__ == "__main__":
    main()
