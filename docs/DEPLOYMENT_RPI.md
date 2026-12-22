# Руководство по развёртыванию Edge-агента на Raspberry Pi

Установка и настройка `edge_agent` на Raspberry Pi под управлением Raspberry Pi OS (Debian 12 Bookworm, 64-bit).

> [!TIP]
> Самый быстрый способ — открыть **Web SPA → «Подключение Raspberry Pi»** (роль Developer), сгенерировать одноразовую команду и выполнить её на RPi:
> ```bash
> curl --noproxy '*' -fsSL http://<server-host>:8000/api/edge/setup/<token> | bash
> ```
> Альтернатива — единый мастер `install.sh`:
> ```bash
> ./install.sh --profile 3 --topology B --output-systemd deploy/systemd
> ```

---

## 1. Системные требования

- **Рекомендуемая платформа:** Raspberry Pi 5 (4 ГБ или 8 ГБ RAM).
- **Минимально поддерживаемая:** Raspberry Pi 3 Model B (64-bit, OS Lite, zram-swap).
- **ОС:** Raspberry Pi OS (Debian 12 Bookworm, 64-bit).
- **Пакеты ОС:** `git`, `python3-venv`, `python3-pip`, `v4l-utils`, `libgl1`, `libglib2.0-0`, `python3-gpiozero`, `python3-lgpio`.

---

## 2. Подготовка ОС и установка

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y git python3-venv python3-pip v4l-utils libgl1 libglib2.0-0 python3-gpiozero python3-lgpio
sudo usermod -aG video,gpio $USER

cd ~
git clone https://github.com/globulator/GrowVision.git
cd GrowVision

# --system-site-packages нужен для python3-gpiozero и python3-lgpio
python3 -m venv --system-site-packages edge_agent/.venv
edge_agent/.venv/bin/pip install --upgrade pip
edge_agent/.venv/bin/pip install -r edge_agent/requirements.txt
```

---

## 3. Модель сегментации (ONNX)

По умолчанию агент ищет модель по пути `edge_agent/models/plant_seg.onnx` (или путь из `MODEL_PATH` / `ONNX_MODEL_PATH`). Файл модели не хранится в репозитории — при наличии скопируйте его на плату в `edge_agent/models/`. Веса HSV-калибровки хранятся в `edge_agent/vision/cv_weights.json`.

---

## 4. Конфигурация `edge_agent/.env`

```bash
cp edge_agent/.env.example edge_agent/.env
```

Основные параметры (`edge_agent/config.py`):

```ini
# URL сервера GrowVision
SERVER_URL=http://192.168.1.100:8000

# Ключ авторизации Edge (совпадает с EDGE_API_KEY в server/.env)
EDGE_API_KEY=your-edge-secret-key-here

# Режим оборудования: 'rpi', 'mock' или 'auto'
HARDWARE_MODE=rpi

# Эмуляция камер синтетикой (только при HARDWARE_MODE=mock)
MOCK_CAMERAS=false

# Путь к ONNX-модели и файлу CV-весов
MODEL_PATH=edge_agent/models/plant_seg.onnx
# CV_WEIGHTS_PATH=edge_agent/vision/cv_weights.json

# Интервалы опроса (с)
HEARTBEAT_INTERVAL_SEC=30
COMMAND_POLL_INTERVAL_SEC=2

# Реле и камера
RELAY_SWITCH_DELAY_MS=200
CAMERA_WARMUP_FRAMES=5
RELAY_ACTIVE_HIGH=true

# Офлайн-очередь кадров
OFFLINE_QUEUE_DIR=edge_agent/offline_queue

# Интервал плановой съёмки (ч) и отладка
CAPTURE_INTERVAL_HOURS=1
DEBUG_MODE=false

# Опционально: ускоренный тестовый интервал (минимум 10 с)
# TEST_CAPTURE_INTERVAL_SEC=30

# Опционально: локальный TCP-мост для платы ESP8266
# ESP_BRIDGE_ENABLED=false
# ESP_BRIDGE_HOST=0.0.0.0
# ESP_BRIDGE_PORT=8080
```

---

## 5. Ручной запуск и systemd

```bash
cd ~/GrowVision
edge_agent/.venv/bin/python -m edge_agent.main
```

Пример `/etc/systemd/system/growvision-edge.service`:
```ini
[Unit]
Description=GrowVision Edge Agent for Raspberry Pi
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/GrowVision
ExecStart=/home/pi/GrowVision/edge_agent/.venv/bin/python -m edge_agent.main
Restart=always
RestartSec=5s
Environment=PYTHONUNBUFFERED=1
KillMode=mixed
TimeoutStopSec=10s

[Install]
WantedBy=multi-user.target
```

Активация и логи:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now growvision-edge.service
journalctl -u growvision-edge.service -f
```

Обновление на плате:
```bash
gv-update
```

---

## 6. Диагностика

- Проверка USB-камер: `ls -la /dev/v4l/by-id/` (агент сканирует `*-video-index0`).
- Если реле работают наоборот — переключите `RELAY_ACTIVE_HIGH` в `edge_agent/.env`.
- Для настройки Wi-Fi на плате используйте `sudo nmtui`.
