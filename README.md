# GrowVision

Система автоматизированного наблюдения за растениями в гидропонных установках и управления микроклиматом. Raspberry Pi по расписанию управляет основным светом и вспышкой (реле или ШИМ/MOSFET, поддержка RGB), выполняет съёмку с камер, рассчитывает проективную площадь листовой поверхности с помощью ONNX-модели сегментации и цветового алгоритма HSV (с калибровкой по ArUco и цветовому эталону) и передаёт кадры с метриками на сервер. Сервер хранит данные в SQLite (WAL), собирает таймлапсы в MP4, координирует модуль климата и полива (ESP8266) и предоставляет API для основного веб-интерфейса (Web SPA), Telegram-бота и CLI.

## Архитектура системы

GrowVision организован как монорепозиторий с изолированными виртуальными окружениями Python (`venv`) для каждого компонента:

- **`server/`** — бэкенд на базе FastAPI и SQLAlchemy (SQLite с WAL-режимом, `workers=1`), обслуживает REST API, MJPEG Live-стримы камер, хранилище медиафайлов (`server/media/`), фоновые задачи (таймауты команд, синхронизация цикла «День/Ночь», планировщик полива и вентиляции ESP), опциональный встроенный TCP-адаптер для ESP8266 и статику Web SPA.
- **`edge_agent/`** — агент управления периферией и съёмкой для Raspberry Pi (поддерживает боевой режим `rpi` и эмуляцию `mock`). Работает с GPIO-реле и ШИМ/MOSFET, RGB-каналами, камерами (V4L2), Live-стримами, ONNX-инференсом, HSV-сегментацией, ArUco и цветовыми маркерами, офлайн-очередью кадров (`edge_agent/offline_queue/`) и опциональным локальным ESP TCP-мостом.
- **`shared/`** — общий модуль сервера и агента: версионирование (`version.py`), логгер, Pydantic-контракты (`schemas.py`), генераторы SVG-маркеров (`markers.py`), логика пинов (`pins.py`), расписания (`schedule.py`), цикла «День/Ночь» (`light_cycle.py`), калибровки CV (`cv_calibration.py`) и протокол ESP-моста (`esp_bridge.py`).
- **`clients/web/`** — основной веб-клиент (Web SPA на чистом HTML5/CSS3/ES6) с максимальным функционалом: галерея и клиентский GIF-экспорт, графики роста с экспортом CSV, ручная переразметка кадров и подстройка CV-весов, Live-стрим камер с V4L2-настройками и автоцветокоррекцией, управление установками, светом (вкл/выкл, ШИМ, RGB, «День/Ночь»), климатом и поливом (ESP), обслуживанием и бэкапами БД, профилями и сессиями, а также одноразовым подключением Raspberry Pi.
- **`clients/telegram_bot/`** — Telegram-бот (`aiogram 3`) для мобильного мониторинга, галереи, сборки MP4-таймлапсов, ручной съёмки, управления светом/RGB/«День/Ночь», климатом и поливом, камерами и сессиями.
- **`clients/cli/`** — консольный клиент (`Typer`, `rich`) для администрирования, автоматизации, работы с установками, камерами, реле, съёмкой, видео, телеметрией и CV-весами.

## Структура репозитория

```
GrowVision/
├── docs/                       # Руководства пользователя, развёртывания и подключения
├── shared/                     # Общий код (версия, схемы, логгер, маркеры, ESP-мост)
├── server/                     # Бэкенд FastAPI, API-роутеры, БД SQLite, core-сервисы и тесты
├── edge_agent/                 # Краевой агент для RPi/Mock, vision-пайплайн, симулятор и тесты
├── clients/
│   ├── web/                    # Основной веб-интерфейс (Web SPA)
│   ├── telegram_bot/           # Telegram-бот (aiogram 3) и тесты
│   └── cli/                    # Консольный интерфейс и тесты
├── scripts/                    # Скрипты установки, обновления (gv-update.sh), ESP и bump-push.sh
├── tests/                      # Сквозные E2E-тесты и тесты установщика
├── install.sh                  # Единый мастер установки и диагностики
├── requirements-dev.txt        # Зависимости для разработки (pytest, ruff)
└── VERSION                     # Источник версии проекта (1.0.0)
```

## Быстрый старт

### Единый мастер установки и диагностики (`./install.sh`)

Мастер работает на стандартной библиотеке Python 3.11+ и запускает `scripts/installer.py`:

```bash
# Интерактивный мастер
./install.sh

# Только диагностика системы, зависимостей и сети (без изменений на диске)
./install.sh --check --non-interactive --profile 6

# Неинтерактивная установка с генерацией systemd-юнитов
./install.sh --non-interactive --profile 1 --topology A --output-systemd deploy/systemd

# Быстрая смена паролей DEVELOPER_PASSWORD и BIOLOGIST_PASSWORD в server/.env
./install.sh --set-passwords
```

Поддерживаемые профили (`--profile`):

1. `1` (`full`) — Server + Edge Agent + Telegram Bot + CLI на одной машине
2. `2` (`server`) — только Server
3. `3` (`edge`) — только Edge Agent (Raspberry Pi)
4. `4` (`bot`) — только Telegram Bot
5. `5` (`cli`) — только CLI
6. `6` (`dev`) — локальная разработка без железа

Топологии (`--topology`): **A** (монолит), **B** (Server+Bot / Edge), **C** (все компоненты на разных хостах).

### Сервер (ручной запуск)

```bash
python3 -m venv server/.venv
server/.venv/bin/pip install -r server/requirements.txt
cp server/.env.example server/.env
server/.venv/bin/python -m server.main
```

- Веб-интерфейс (Web SPA): `http://127.0.0.1:8000/`
- Документация OpenAPI (Swagger UI): `http://127.0.0.1:8000/docs`

### Edge-агент (Raspberry Pi / Mock)

```bash
python3 -m venv edge_agent/.venv
edge_agent/.venv/bin/pip install -r edge_agent/requirements.txt
cp edge_agent/.env.example edge_agent/.env

# Локальный запуск в mock-режиме
HARDWARE_MODE=mock edge_agent/.venv/bin/python -m edge_agent.main

# Посев тестовых кадров через встроенный симулятор
edge_agent/.venv/bin/python -m edge_agent.simulator seed --installation 1 --frames 12
```

### Telegram-бот

```bash
python3 -m venv clients/telegram_bot/.venv
clients/telegram_bot/.venv/bin/pip install -r clients/telegram_bot/requirements.txt
cp clients/telegram_bot/.env.example clients/telegram_bot/.env
clients/telegram_bot/.venv/bin/python -m clients.telegram_bot.main
```

### Консольный клиент (CLI)

```bash
python3 -m venv clients/cli/.venv
clients/cli/.venv/bin/pip install -r clients/cli/requirements.txt
cp clients/cli/.env.example clients/cli/.env
clients/cli/.venv/bin/python -m clients.cli.main shell
```

### Утилиты в `scripts/`

- `scripts/gv-update.sh` (`gv-update`) — `git pull --ff-only`, обновление зависимостей всех найденных `.venv` и перезапуск установленных systemd-служб (`growvision-server`, `growvision-bot`, `growvision-edge`).
- `scripts/install_server.sh` — развёртывание сервера и бота на Linux с генерацией `server/.env`, systemd-служб и `/usr/local/bin/gv-update`.
- `scripts/configure_esp.py` — настройка Wi-Fi и адреса сервера на модуле ESP8266 по TCP (порт `7931`).
- `scripts/bump-push.sh` — автоматическое увеличение patch-версии в `VERSION`, коммит и `git push origin main`.

### Разработка: тесты и линтинг

Выполняется из клона репозитория:

```bash
for v in server edge_agent clients/cli clients/telegram_bot; do
  $v/.venv/bin/pip install -r requirements-dev.txt
done

PYTHONPATH=. server/.venv/bin/python -m pytest server/tests -q
PYTHONPATH=. server/.venv/bin/python -m pytest tests/e2e -q
PYTHONPATH=. edge_agent/.venv/bin/python -m pytest edge_agent/tests -q
PYTHONPATH=. clients/cli/.venv/bin/python -m pytest clients/cli/tests -q
PYTHONPATH=. clients/telegram_bot/.venv/bin/python -m pytest clients/telegram_bot/tests -q

server/.venv/bin/ruff check .
server/.venv/bin/ruff format --check .
```

## Документация

- [Руководство пользователя](docs/USER_GUIDE.md): Web SPA, Telegram-бот, CLI и инструменты тестирования
- [Развёртывание сервера](docs/DEPLOYMENT_SERVER.md): сервер, бот, ESP-адаптер и systemd
- [Развёртывание Edge-агента](docs/DEPLOYMENT_RPI.md): Raspberry Pi, ONNX/CV и systemd
- [Подключение оборудования](docs/HARDWARE_WIRING.md): GPIO, реле, ШИМ/MOSFET, камеры и ESP8266
