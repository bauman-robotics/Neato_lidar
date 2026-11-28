#!/usr/bin/env python3
"""Проверка веб-интерфейса в настоящем браузере (Playwright/Chromium).

    ./venv/bin/python tools/smoke.py            # скриншоты в reports/
    ./venv/bin/python tools/smoke.py --url http://127.0.0.1:8092

Предполагается, что стенд уже поднят: ./tools/demo.sh (эмулятор + супервизор).
Скрипт проходит путь пользователя: выбор порта -> подключение -> скан ->
консоль LDS -> запись CSV. Ошибки JS считаются провалом.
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
OUT = ROOT / "reports"
OUT.mkdir(exist_ok=True)
FAILED: list[str] = []


def find_chrome() -> str | None:
    """Chromium из кеша Playwright: иначе playwright требует ровно свою сборку."""
    import glob
    import os
    base = Path.home() / ".cache" / "ms-playwright"
    patterns = (
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium-*/chrome-linux64/chrome",
    )
    for pat in patterns:
        for path in sorted(glob.glob(str(base / pat)), reverse=True):
            if os.access(path, os.X_OK):
                return path
    return None


def check(name: str, cond: bool, extra: str = ""):
    print(f"[{'OK  ' if cond else 'FAIL'}] {name}" + (f" — {extra}" if extra else ""),
          flush=True)
    if not cond:
        FAILED.append(name)


def api(path: str, method: str = "GET", body: dict | None = None, base: str = ""):
    url = base + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "detail": e.read().decode()[:300]}
    except Exception as e:
        return {"ok": False, "detail": str(e)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8092")
    ap.add_argument("--headless", action="store_true", default=True)
    args = ap.parse_args()
    sup = "http://127.0.0.1:8091"

    st = api("/api/health", base=sup)
    if not st.get("ok"):
        print("супервизор не отвечает — сначала ./tools/demo.sh", file=sys.stderr)
        return 2

    # исходное состояние: лидар лучше отключить, чтобы увидеть выбор порта
    st_dir = api("/api/status", base=sup)
    if st_dir.get("connected") and st_dir.get("link"):
        port = st_dir["link"]["port"]
        perm = api("/api/permit", "POST",
                   {"port": port, "note": "smoke", "ttl": 600}, base=sup)
        if perm.get("token"):
            api("/api/disconnect", "POST", {"token": perm["token"]}, base=sup)
        else:
            print("не удалось получить разрешение на отключение:", perm, file=sys.stderr)
        time.sleep(0.6)

    from playwright.sync_api import sync_playwright

    js_errors: list[str] = []
    with sync_playwright() as pw:
        exe = find_chrome()
        browser = pw.chromium.launch(headless=True, executable_path=exe,
                                     args=["--disable-gpu", "--no-sandbox",
                                           "--no-first-run", "--disable-dev-shm-usage"])
        ctx = browser.new_context(viewport={"width": 1500, "height": 940},
                                  device_scale_factor=1)
        page = ctx.new_page()
        page.on("console", lambda m: js_errors.append(f"{m.type}: {m.text}")
                if m.type in ("error",) else None)
        page.on("pageerror", lambda e: js_errors.append(f"pageerror: {e}"))

        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_timeout(1800)
        check("страница загрузилась", page.title() != "")
        check("показан выбор порта", page.is_visible("#picker"))
        items = page.locator(".pitem")
        check("список портов не пуст", items.count() > 0, f"портов: {items.count()}")
        page.screenshot(path=str(OUT / "01_picker.png"))

        # --- путь пользователя: выбрать порт и подключиться ---
        demo = page.locator(".pitem", has_text="эмулятор").first
        if demo.count() == 0:
            demo = items.first
        demo.click()
        page.click("#pk-connect")
        page.wait_for_timeout(2500)
        check("выбор порта скрылся после подключения",
              not page.is_visible("#picker"))
        page.screenshot(path=str(OUT / "02_scan.png"))

        page.wait_for_timeout(2500)
        rpm = page.inner_text("#pill-rpm")
        state = page.inner_text("#pill-state")
        check("идёт поток", "поток" in state, state)
        check("rpm в шапке", any(ch.isdigit() for ch in rpm), rpm)
        # лучи приходят волной — ждём, пока оборот наполнится
        n_filled, filled = 0, ""
        for _ in range(12):
            filled = page.inner_text("#t-filled .v").strip()     # например "240/360"
            n_filled = int(filled.split("/")[0]) if "/" in filled else 0
            if n_filled >= 300:
                break
            page.wait_for_timeout(250)
        check("лучей в обороте", n_filled >= 300, filled)

        # --- проверка, что на канвасе реально что-то нарисовано ---
        painted = page.evaluate("""() => {
            const c = document.getElementById('view');
            const g = c.getContext('2d');
            const d = g.getImageData(0, 0, c.width, c.height).data;
            let n = 0;
            for (let i = 0; i < d.length; i += 4) {
                if (d[i] > 40 || d[i+1] > 40 || d[i+2] > 40) n++;
            }
            return n;
        }""")
        check("на холсте есть точки", painted > 300, f"пикселей: {painted}")

        # --- консоль LDS ---
        page.click("text=Версия")
        page.wait_for_timeout(2500)
        cons = page.inner_text("#pre-console")
        check("консоль вернула версию", "Piccolo" in cons or "Runtime" in cons,
              cons.split("\n")[1][:70] if "\n" in cons else cons[:70])
        page.screenshot(path=str(OUT / "03_console.png"))

        # --- запись CSV ---
        page.fill("#inp-rec", "smoke_test")
        page.click("#btn-rec")
        page.wait_for_timeout(2600)
        page.click("#btn-rec")
        page.wait_for_timeout(800)
        rec = api("/api/records", base=args.url)
        names = [x["name"] for x in rec.get("items", [])]
        check("CSV записан", any(n.startswith("smoke_test") for n in names),
              ", ".join(names[:4]))

        # --- линейный вид ---
        page.select_option("#sel-view", "linear")
        page.wait_for_timeout(1200)
        page.screenshot(path=str(OUT / "04_linear.png"))

        page.select_option("#sel-view", "polar")
        page.fill("#inp-console", "Help")
        page.wait_for_timeout(600)
        page.screenshot(path=str(OUT / "05_full.png"), full_page=True)

        # --- страница супервизора ---
        page2 = ctx.new_page()
        page2.goto(sup + "/", wait_until="domcontentloaded")
        page2.wait_for_timeout(1200)
        page2.screenshot(path=str(OUT / "06_supervisor.png"), full_page=True)
        check("страница супервизора открылась",
              "Супервизор" in page2.title(), page2.title())

        errors = api("/api/status", base=args.url)
        check("нет JS-ошибок", len(js_errors) == 0,
              " | ".join(js_errors[:3]) if js_errors else "")
        browser.close()

    # --- запись через CLI (curl-путь), без браузера ---
    print()
    if FAILED:
        print(f"ПРОВАЛЕНО: {len(FAILED)} — " + ", ".join(FAILED))
        return 1
    print("smoke: всё в порядке, скриншоты в reports/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
