# Инструменты и запуск (для агента) — Neato XV Lidar

Отдельный проект: вращающийся 2D-лидар Neato XV, мост через USB-UART,
веб-интерфейс + супервизор. Репозиторий:
`github.com/bauman-robotics/Neato_lidar` (ветка `main`).

---

## 1. Где что лежит

| что | путь / порт |
|---|---|
| корень проекта | `<repo>/Neato_lidar` (внутри стенда — `/home/ypc/projects/07_Manipulator_no_BLDC_motors/Neato_lidar`) |
| супервизор (владелец порта) | `supervisor/supervisor.py`, порт **8091** |
| веб-интерфейс (GUI) | `server/app.py` + `server/static/index.html`, порт **8092** |
| мост к лидару | `server/lidar_link.py` |
| утилиты | `tools/lidarctl.py`, `tools/fake_lidar.py`, `tools/smoke.py`, `tools/test_link.py`, `tools/demo.sh` |
| python-окружение | `./venv/bin/python` (venv НЕ в git — создаётся на месте) |
| данные | `data/` (CSV сканов, скриншоты — в `.gitignore`), отчёты `reports/` |
| логи | `logs/` (`supervisor.pid`, `*.log`) |

## 2. Зависимости
`requirements.txt`:
```
fastapi==0.162.2
uvicorn==0.54.0
pyserial==3.5
```
`requirements-dev.txt` (только для smoke-теста интерфейса): `playwright==1.58.0`.

Установка с нуля:
```bash
cd Neato_lidar
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
# для проверки GUI (необязательно):
./venv/bin/pip install -r requirements-dev.txt
```

⚠️ `playwright` требует браузеров. В этом стенде они лежат **вне** проекта:
`PLAYWRIGHT_BROWSERS_PATH=/home/ypc/projects/07_Manipulator_no_BLDC_motors/.pw-browsers`.
Без этой переменной `tools/smoke.py` упадёт «Executable doesn't exist».

## 3. Запуск
```bash
./start.sh                    # поднять супервизор (:8091) + GUI (:8092)
./start.sh /dev/ttyUSB0       # сразу подключиться к порту лидара
./start.sh /dev/ttyUSB0 115200  # ... с явным baud
./start.sh status             # состояние и последние события
./start.sh log                # последние 40 строк журнала
./start.sh stop               # остановить всё
```
Открыть: **http://127.0.0.1:8092**

Проверка живости:
```bash
curl -s -m 2 http://127.0.0.1:8091/api/health
curl -s -m 2 "http://127.0.0.1:8091/api/scan" | head -c 300
```

## 4. Железо / порт
- лидар Neato XV подключается через USB-UART адаптер (`/dev/ttyUSB*`,
  CP210x/CH340/PL2303 — все три драйвера в системе есть);
- рабочие скорости: 115200 (по умолчанию) и 230400;
- **единственный владелец порта — супервизор.** GUI ходит только через него,
  прямое открытие порта из GUI запрещено (иначе конфликт и «порт занят»);
- без железа можно гонять фейк: `tools/fake_lidar.py` (см. README проекта).

## 5. Права и песочница
| проблема | решение |
|---|---|
| `/dev/ttyUSB0` не виден из песочницы агента | запускать через `./start.sh` (супервизор вне песочницы) или попросить пользователя открыть порт |
| `Permission denied` на порт | `sudo usermod -aG dialout $USER` + перелогин, или `sudo chmod 666 /dev/ttyUSB0` |
| порт занят другой программой | `sudo fuser -v /dev/ttyUSB0`, затем `./start.sh stop` |
| GUI не поднимается | смотреть `logs/supervisor.log`, проверить, что 8091/8092 свободны (`ss -ltnp \| grep 809`) |

## 6. Проверка после изменений
```bash
./start.sh stop && ./start.sh          # чистовой перезапуск
curl -s http://127.0.0.1:8091/api/health
PLAYWRIGHT_BROWSERS_PATH=/home/ypc/projects/07_Manipulator_no_BLDC_motors/.pw-browsers \
  ./venv/bin/python tools/smoke.py      # если установлен playwright
```
Ожидаемо: health = ok, страница открывается, сканы идут (в GUI виден сектор).

## 7. Git-правила проекта
- репозиторий **отдельный** от стенда `Manipulator_no_BLDC_motors`;
- в `.gitignore` уже: `venv/`, `__pycache__/`, `*.pyc`, `logs/*.log|out|pid`,
  `data/*.csv`, `data/shots/*.png`, `reports/*.png`, `.token.json`;
- **никогда не коммитить** `:USERPROFILE*`, `id_*`, `*.pem`, `*.key`,
  `.token.json` (в основном репозитории уже был инцидент с приватным ключом).

## 8. Быстрый чек-лист
```
[ ] venv есть и зависимости стоят
[ ] лидар виден: ls /dev/ttyUSB*
[ ] ./start.sh → health ok, GUI :8092 открывается
[ ] порт не занят другим процессом
[ ] при правках GUI — перечитать страницу (Ctrl+Shift+R), проверить сканы
```
