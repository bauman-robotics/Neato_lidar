#!/usr/bin/env bash
# Демо без железа: эмулятор лидара Neato на PTY + супервизор + веб-интерфейс.
#
#   ./tools/demo.sh            # эмулятор 300 rpm, порт выбирается в браузере
#   ./tools/demo.sh --connect  # сразу подключиться к эмулятору
#   ./tools/demo.sh 240        # другие обороты
#
# Внимание: PTY-порт существует, пока жив этот процесс, и виден только
# процессам, запущенным из этого же скрипта (одно пространство имён /dev/pts).
set -uo pipefail
cd "$(dirname "$0")/.."

RPM=300
AUTO=""
for a in "$@"; do
    case "$a" in
        --connect) AUTO=1 ;;
        *)         RPM="$a" ;;
    esac
done

if [ ! -x ./venv/bin/python ]; then
    echo "нет ./venv — сначала запустите ./start.sh (он создаст окружение)" >&2
    exit 1
fi

mkdir -p logs data
./venv/bin/python tools/fake_lidar.py --rpm "$RPM" > logs/fake.log 2>&1 &
FAKE_PID=$!
cleanup() { kill "$FAKE_PID" 2>/dev/null; }
trap cleanup EXIT INT TERM

sleep 1.2
PORT="$(cat data/fake_port.txt 2>/dev/null || true)"
if [ -z "${PORT:-}" ] || [ ! -e "$PORT" ]; then
    echo "эмулятор не создал порт, смотрите logs/fake.log" >&2
    tail -10 logs/fake.log 2>/dev/null
    exit 1
fi
echo "эмулятор лидара: $PORT (rpm $RPM)"

ARGS=(--port 8091 --gui-port 8092 --default-port "$PORT")
[ -n "$AUTO" ] && ARGS+=(--serial "$PORT")
echo "супервизор: http://127.0.0.1:8091   веб-интерфейс: http://127.0.0.1:8092"
exec ./venv/bin/python supervisor/supervisor.py "${ARGS[@]}"
