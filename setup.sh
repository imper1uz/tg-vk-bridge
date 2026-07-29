#!/bin/bash

# Остановка скрипта при любой ошибке
set -e

# Имя вашего сервиса в systemd
SERVICE_NAME="tg-vk-bridge"

# Получаем абсолютный путь к текущей папке проекта
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(whoami)"

# Проверяем наличие виртуального окружения
if [ -f "$PROJECT_DIR/.venv/bin/python" ]; then
    PYTHON_EXEC="$PROJECT_DIR/.venv/bin/python"
elif [ -f "$PROJECT_DIR/venv/bin/python" ]; then
    PYTHON_EXEC="$PROJECT_DIR/venv/bin/python"
else
    # Если venv нет, используем системный python3
    PYTHON_EXEC="$(which python3)"
fi

SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

echo "=========================================="
echo " Настройка systemd сервиса: $SERVICE_NAME"
echo "=========================================="
echo "Путь к проекту: $PROJECT_DIR"
echo "Исполнитель Python: $PYTHON_EXEC"
echo "Пользователь: $USER_NAME"
echo "------------------------------------------"

# Проверка на наличие main.py
if [ ! -f "$PROJECT_DIR/main.py" ]; then
    echo "[Ошибка] Файл main.py не найден в папке $PROJECT_DIR!"
    exit 1
fi

# Проверка на наличие .env
if [ ! -f "$PROJECT_DIR/.env" ]; then
    echo "[Предупреждение] Файл .env не найден! Убедитесь, что вы создали его перед запуском."
fi

# Генерируем .service файл
echo "Создание сервисного файла в $SERVICE_FILE..."

sudo bash -c "cat <<EOF > $SERVICE_FILE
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
EOF"

# Перезагружаем конфигурацию systemd и запускаем сервис
echo "Перезагрузка конфигурации systemd..."
sudo systemctl daemon-reload

echo "Включение автозапуска сервиса при загрузке системы..."
sudo systemctl enable "$SERVICE_NAME"

echo "Запуск сервиса..."
sudo systemctl restart "$SERVICE_NAME"

echo "------------------------------------------"
echo "[Успех] Сервис $SERVICE_NAME успешно установлен и запущен!"
echo "Статус сервиса можно проверить командой:"
echo "  sudo systemctl status $SERVICE_NAME"
echo "Логи работы можно посмотреть командой:"
echo "  sudo journalctl -u $SERVICE_NAME -f"
echo "=========================================="