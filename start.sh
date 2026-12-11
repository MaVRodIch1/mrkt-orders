#!/usr/bin/env bash
# Запуск на Linux / macOS: ./start.sh  (без аргументов откроется меню)
set -e
cd "$(dirname "$0")"

PY=""
for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
        PY="$c"; break
    fi
done
if [ -z "$PY" ]; then
    echo "Нужен Python 3.10 или новее."
    echo "  Ubuntu/Debian: sudo apt install python3 python3-venv python3-pip"
    echo "  macOS:         brew install python  (или с https://www.python.org/downloads/)"
    exit 1
fi

if [ ! -x .venv/bin/python ]; then
    echo "Создаю окружение .venv ..."
    "$PY" -m venv .venv || { echo "Не получилось. На Ubuntu/Debian: sudo apt install python3-venv"; exit 1; }
fi
if ! cmp -s requirements.txt .venv/requirements.installed; then
    echo "Устанавливаю зависимости ..."
    .venv/bin/python -m pip install --disable-pip-version-check -q -r requirements.txt
    cp requirements.txt .venv/requirements.installed
fi

exec .venv/bin/python -m mrkt_orders "$@"
