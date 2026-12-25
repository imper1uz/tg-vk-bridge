#!/usr/bin/env bash
# Безопасная установка/обновление tg-vk-bridge в /opt/tg-vk-bridge.
# Существующий .env НЕ перезаписывается и НЕ удаляется.
set -euo pipefail

SERVICE_NAME="tg-vk-bridge"
SERVICE_USER="tg-vk-bridge"
PROJECT_DIR="/opt/tg-vk-bridge"
NO_RESTART=0
ORIGINAL_ARGS=("$@")

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-restart)
            NO_RESTART=1
            shift
            ;;
        --dir)
            if [[ $# -lt 2 ]]; then
                echo "Для --dir укажите путь каталога" >&2
                exit 2
            fi
            PROJECT_DIR="$2"
            shift 2
            ;;
        -h|--help)
            echo "Использование: sudo ./setup.sh [--dir /opt/tg-vk-bridge] [--no-restart]"
            exit 0
            ;;
        *)
            echo "Неизвестный параметр: $1 (справка: --help)" >&2
            exit 2
            ;;
    esac
done

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_TARGET="/etc/systemd/system/${SERVICE_NAME}.service"

if [[ $EUID -ne 0 ]]; then
    if command -v sudo >/dev/null 2>&1; then
        exec sudo -- bash "$0" "${ORIGINAL_ARGS[@]}"
    fi
    echo "Запустите скрипт от root (или установите sudo)" >&2
    exit 1
fi

if [[ ! -f "$SRC_DIR/main.py" || ! -f "$SRC_DIR/requirements.txt" || ! -f "$SRC_DIR/tg-vk-bridge.service" ]]; then
    echo "Скрипт должен лежать в корне репозитория рядом с main.py, requirements.txt и tg-vk-bridge.service" >&2
    exit 1
fi

echo "=========================================="
echo "Установка/обновление ${SERVICE_NAME}"
echo "Каталог: ${PROJECT_DIR}"
echo "=========================================="

if ! dpkg -s python3 python3-venv >/dev/null 2>&1; then
    echo "Устанавливаю python3 и python3-venv..."
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3 python3-venv
fi

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    echo "Создаю системного пользователя ${SERVICE_USER}..."
    useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$PROJECT_DIR/tests"

if [[ "$SRC_DIR" != "$PROJECT_DIR" ]]; then
    for file in main.py requirements.txt .env.example .gitignore README.md tg-vk-bridge.service; do
        install -m 0644 "$SRC_DIR/$file" "$PROJECT_DIR/$file"
    done
    install -m 0644 "$SRC_DIR/tests/test_bridge.py" "$PROJECT_DIR/tests/test_bridge.py"
fi

if [[ ! -f "$PROJECT_DIR/.env" ]]; then
    echo "Файл .env отсутствует — создаю шаблон из .env.example."
    install -m 0640 -o root -g "$SERVICE_USER" "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env"
else
    echo "Существующий .env сохранён без изменений."
fi

if [[ ! -x "$PROJECT_DIR/.venv/bin/python" ]]; then
    echo "Создаю виртуальное окружение .venv..."
    python3 -m venv "$PROJECT_DIR/.venv"
fi

echo "Устанавливаю зависимости в .venv (без удаления окружения)..."
"$PROJECT_DIR/.venv/bin/python" -m pip install \
    --disable-pip-version-check \
    --no-input \
    --timeout 30 \
    --retries 5 \
    -r "$PROJECT_DIR/requirements.txt"
"$PROJECT_DIR/.venv/bin/python" -m pip check

# Код и venv принадлежат root и доступны сервису только для чтения.
chown -R root:root "$PROJECT_DIR"
chmod -R u=rwX,go=rX "$PROJECT_DIR"
chown root:"$SERVICE_USER" "$PROJECT_DIR/.env"
chmod 0640 "$PROJECT_DIR/.env"

install -m 0644 "$PROJECT_DIR/tg-vk-bridge.service" "$UNIT_TARGET"
systemd-analyze verify "$UNIT_TARGET"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME.service" >/dev/null

if ! runuser -u "$SERVICE_USER" -- "$PROJECT_DIR/.venv/bin/python" - "$PROJECT_DIR/.env" <<'PY'
import os
import sys
from dotenv import load_dotenv

load_dotenv(sys.argv[1], override=True)
required = ("TG_BOT_TOKEN", "TG_CHAT_ID", "VK_TOKEN", "VK_GROUP_ID")
missing = [key for key in required if not os.getenv(key)]
peer = os.getenv("VK_PEER_ID") or os.getenv("VK_CHAT_ID")
if missing or not peer:
    raise SystemExit(1)
PY
then
    echo "ОШИБКА: заполните токены и ID чатов в ${PROJECT_DIR}/.env."
    echo "Сервис не перезапускался. После заполнения выполните:"
    echo "  systemctl restart ${SERVICE_NAME}.service"
    exit 2
fi

if [[ "$NO_RESTART" -eq 1 ]]; then
    echo "Готово (--no-restart: сервис не перезапускался)."
    exit 0
fi

echo "Перезапускаю ${SERVICE_NAME}.service..."
systemctl restart "${SERVICE_NAME}.service"
sleep 3
systemctl status "${SERVICE_NAME}.service" --no-pager -l || true

echo "Логи: journalctl -u ${SERVICE_NAME}.service -f"
