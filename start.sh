#!/usr/bin/env bash
# Запуск/остановка лидара Neato: супервизор (:8091) + веб-интерфейс (:8092).
#
#   ./start.sh                     # поднять всё, порт лидара выбирается в браузере
#   ./start.sh /dev/ttyUSB1        # поднять и сразу подключиться к порту
#   ./start.sh /dev/ttyUSB1 115200 # ... с явным baud
#   ./start.sh stop                # остановить супервизор вместе с GUI
#   ./start.sh status              # состояние и последние события
#   ./start.sh log                 # последние 40 строк журнала
#
# Супервизор — единственный владелец последовательного порта; веб-интерфейс
# обращается к лидару только через него.
set -uo pipefail
cd "$(dirname "$0")"

SUP_PORT=8091
GUI_PORT=8092
PIDFILE="logs/supervisor.pid"
mkdir -p logs data

SUP_URL="http://127.0.0.1:${SUP_PORT}"

http_alive() { curl -s -m 2 "${SUP_URL}/api/health" >/dev/null 2>&1; }

sup_pid() {
    if [ -f "$PIDFILE" ]; then
        local pid; pid="$(cat "$PIDFILE" 2>/dev/null)"
        if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null; then echo "$pid"; return 0; fi
    fi
    return 1
}

ensure_venv() {
    if [ -x ./venv/bin/python ]; then return 0; fi
    echo "создаю виртуальное окружение ./venv ..."
    python3 -m venv venv || { echo "не удалось создать venv" >&2; exit 1; }
    ./venv/bin/pip -q install --upgrade pip >/dev/null 2>&1
    ./venv/bin/pip -q install -r requirements.txt || exit 1
}

cmd_start() {
    local serial="${1:-none}" baud="${2:-115200}"
    if http_alive; then
        echo "супервизор уже работает: ${SUP_URL} (pid $(sup_pid || echo '?'))"
        echo "веб-интерфейс: http://127.0.0.1:${GUI_PORT}"
        exit 0
    fi
    ensure_venv
    local args=(--port "$SUP_PORT" --gui-port "$GUI_PORT" --baud "$baud")
    [ "$serial" != "none" ] && args+=(--serial "$serial")
    setsid ./venv/bin/python supervisor/supervisor.py "${args[@]}" \
        >>logs/supervisor.out 2>&1 < /dev/null &
    echo $! > "$PIDFILE"
    echo -n "запуск супервизора ${SUP_URL} "
    for _ in $(seq 1 60); do
        if http_alive; then echo "— готово"; break; fi
        echo -n "."
        sleep 0.5
    done
    if ! http_alive; then
        echo " — не поднялся, смотрите logs/supervisor.out" >&2
        tail -20 logs/supervisor.out 2>/dev/null
        exit 1
    fi
    echo -n "веб-интерфейс http://127.0.0.1:${GUI_PORT} "
    for _ in $(seq 1 40); do
        code=$(curl -s -o /dev/null -w '%{http_code}' -m 2 "http://127.0.0.1:${GUI_PORT}/" || true)
        [ "$code" = "200" ] && { echo "— готово"; break; }
        echo -n "."
        sleep 0.5
    done
    [ "${code:-}" = "200" ] || echo "— не ответил (см. logs/gui.log)"
    echo
    echo "откройте: http://127.0.0.1:${GUI_PORT}"
    echo "супервизор (разрешения, аудит): ${SUP_URL}"
    echo "порты: $(ls /dev/ttyUSB* /dev/ttyACM* 2>/dev/null | tr '\n' ' ')"
}

cmd_stop() {
    if http_alive; then
        echo "останавливаю супервизор по API..."
        curl -s -m 5 -X POST "${SUP_URL}/api/shutdown" >/dev/null 2>&1
        sleep 1.5
    fi
    local pid; pid="$(sup_pid || true)"
    if [ -n "${pid:-}" ]; then
        kill "$pid" 2>/dev/null
        sleep 1
        kill -9 "$pid" 2>/dev/null
    fi
    fuser -k "${SUP_PORT}/tcp" "${GUI_PORT}/tcp" 2>/dev/null || true
    pkill -f "server.app --supervisor" 2>/dev/null || true
    rm -f "$PIDFILE"
    echo "остановлено"
}

case "${1:-start}" in
    start)  cmd_start "none" "115200" ;;
    stop)   cmd_stop ;;
    status)
        if http_alive; then
            echo "супервизор: работает ${SUP_URL} (pid $(sup_pid || echo '?'))"
            curl -s "${SUP_URL}/api/status" | ./venv/bin/python -m json.tool 2>/dev/null | head -40
        else
            echo "супервизор не запущен"
        fi
        ;;
    log)
        if [ -f logs/audit.log ]; then tail -40 logs/audit.log; else echo "журнала нет"; fi
        ;;
    *)
        if [[ "${1:-}" == /dev/* ]]; then
            cmd_start "$1" "${2:-115200}"
        else
            echo "использование: $0 [/dev/ttyUSB1] [baud] | stop | status | log" >&2
            exit 2
        fi
        ;;
esac
