# Руководство по развёртыванию сервера и Telegram-бота GrowVision

Установка, настройка и эксплуатация бэкенда **GrowVision** и Telegram-бота на Linux (Ubuntu 22.04/24.04 LTS или Debian 12 64-bit).

> [!TIP]
> > Рекомендуемый способ — единый мастер `install.sh` или скрипт `scripts/install_server.sh`:
> ```shell
> ./install.sh --profile 2 --topology B --output-systemd deploy/systemd
> # или диагностика без изменений:
> ./install.sh --check --non-interactive --profile 2
> ```

## 1. Системные требования

- Linux (Ubuntu 22.04/24.04 LTS, Debian 12 64-bit), Python **3.11+**.
- Системные пакеты: `git`, `python3-venv`, `python3-pip`, `curl`, `sqlite3`, `ffmpeg` (с `libx264` для кодирования MP4).
- Открытый TCP-порт `8000` (и `8080`, если включён встроенный ESP TCP-адаптер).

## 2. Подготовка системы и клонирование

```bash
sudo apt update && sudo apt install -y git python3-venv python3-pip curl sqlite3 ffmpeg ufw

sudo ufw allow 22/tcp comment 'SSH'
sudo ufw allow 8000/tcp comment 'GrowVision Server'
# При использовании ESP TCP-адаптера:
# sudo ufw allow 8080/tcp comment 'GrowVision ESP Adapter'
sudo ufw enable

cd /opt
sudo git clone https://github.com/globulator/GrowVision.git
sudo chown -R $USER:$USER /opt/GrowVision
cd /opt/GrowVision
```

> [!IMPORTANT]
> Версия в `shared/version.py` берётся из файла `VERSION`. При наличии `.git` к ней добавляется короткий хэш коммита (`1.0.0-<hash>`).
>

Виртуальные окружения:

```bash
python3 -m venv server/.venv
server/.venv/bin/pip install --upgrade pip
server/.venv/bin/pip install -r server/requirements.txt

python3 -m venv clients/telegram_bot/.venv
clients/telegram_bot/.venv/bin/pip install --upgrade pip
clients/telegram_bot/.venv/bin/pip install -r clients/telegram_bot/requirements.txt
```

## 3. Конфигурация `server/.env`

```bash
cp server/.env.example server/.env
chmod 600 server/.env
```

Все параметры, поддерживаемые `server/config.py`:

```
# Сетевой интерфейс и порт
SERVER_HOST=0.0.0.0
SERVER_PORT=8000

# Путь к базе SQLite (WAL включается автоматически)
DATABASE_URL=sqlite:///./growvision.db

# Ключи авторизации
EDGE_API_KEY=...
CLIENT_API_KEY=...

# Пароли встроенных ролей (можно задать через ./install.sh --set-passwords)
BIOLOGIST_PASSWORD=...
DEVELOPER_PASSWORD=...

# Параметры видео таймлапсов
VIDEO_MAX_FPS=10
VIDEO_MIN_DURATION_SEC=2

# Опционально: URL репозитория и адрес сервера для bootstrap-скрипта Edge
REPO_URL=https://github.com/globulator/GrowVision.git
# EDGE_SERVER_URL=http://<server-host>:8000

# Опционально: режим mock и параметры бота
# MOCK_MODE=false
# BOT_USERNAME=
# TELEGRAM_BOT_TOKEN=

# Опционально: встроенный TCP-адаптер для платы ESP8266
# ESP_ADAPTER_ENABLED=false
# ESP_ADAPTER_HOST=0.0.0.0
# ESP_ADAPTER_PORT=8080
```

### Смена паролей ролей

```bash
./install.sh --set-passwords
# или неинтерактивно через stdin:
printf '%s\n' 'ВашПароль' | ./install.sh --set-passwords --developer-password-stdin
printf '%s\n' 'ПарольБиолога' | ./install.sh --set-passwords --biologist-password-stdin
```

После ручной правки `server/.env` перезапустите службу:

```bash
sudo systemctl restart growvision-server
```

## 4. Конфигурация `clients/telegram_bot/.env`

```bash
cp clients/telegram_bot/.env.example clients/telegram_bot/.env
```

Заполните `TELEGRAM_BOT_TOKEN`, `SERVER_URL` (`http://127.0.0.1:8000`), `CLIENT_API_KEY` (совпадает с `server/.env`), при необходимости `WEB_PUBLIC_URL`, `TELEGRAM_PROXY` и `BOT_DEBUG_LOG`.

## 5. Запуск и systemd-службы

> [!NOTE]
> Сервер запускается строго в **один воркер** (`workers=1`), так как состояние Live-стримов, одноразовые токены настройки Edge и очереди команд хранятся в памяти процесса.
>

Ручная проверка:

```bash
server/.venv/bin/python -m server.main
clients/telegram_bot/.venv/bin/python -m clients.telegram_bot.main
```

Автоматическая установка служб, `sudoers` и утилиты `/usr/local/bin/gv-update`:

```bash
./scripts/install_server.sh
```

Управление службами:

```bash
sudo systemctl status growvision-server growvision-bot
sudo journalctl -u growvision-server -f
sudo journalctl -u growvision-bot -f
```

Обновление (git pull, обновление `.venv` и перезапуск служб):

```bash
gv-update
```
