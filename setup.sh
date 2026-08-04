#!/usr/bin/env bash

set -euo pipefail

SERVICE_NAME="tg-vk-bridge"

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(whoami)"

VENV_DIR="$PROJECT_DIR/.venv"
PYTHON_VERSION="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"

PYTHON_EXEC="$VENV_DIR/bin/python"
PIP_EXEC="$VENV_DIR/bin/pip"

SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

echo "=========================================="
echo "Установка $SERVICE_NAME"
echo "=========================================="

if [ ! -f "$PROJECT_DIR/main.py" ]; then
    echo "Ошибка: main.py не найден."
    exit 1
fi

echo
echo "Устанавливаем системные зависимости..."

sudo apt update

sudo apt install -y \
    python3 \
    python3-pip \
    "python${PYTHON_VERSION}-venv"

echo
echo "Удаляем старое виртуальное окружение..."
rm -rf "$VENV_DIR"

echo
echo "Создаем виртуальное окружение..."
python3 -m venv "$VENV_DIR"

echo
echo "Обновляем pip..."
"$PYTHON_EXEC" -m pip install --upgrade pip setuptools wheel

if [ -f "$PROJECT_DIR/requirements.txt" ]; then
    echo
    echo "Устанавливаем зависимости проекта..."
    "$PIP_EXEC" install -r "$PROJECT_DIR/requirements.txt"
else
    echo
    echo "Предупреждение: requirements.txt не найден."
fi

echo
echo "Создаем systemd сервис..."

sudo tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=Telegram to VK Sync Bridge Bot
After=network.target

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$PROJECT_DIR
ExecStart=$PYTHON_EXEC $PROJECT_DIR/main.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

echo
echo "Перезагружаем systemd..."

sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"
sudo systemctl restart "$SERVICE_NAME"

echo
echo "=========================================="
echo "Готово!"
echo "=========================================="

echo
echo "Статус:"
echo "sudo systemctl status $SERVICE_NAME"

echo
echo "Логи:"
echo "sudo journalctl -u $SERVICE_NAME -f"
