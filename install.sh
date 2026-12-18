#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
    echo "Ошибка: python3 не найден. Установите Python 3.11+ (например: sudo apt install -y python3 python3-venv python3-pip v4l-utils)." >&2
    exit 1
fi

if ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"; then
    echo "Ошибка: требуется Python 3.11+. Обновите python3 (например: sudo apt install -y python3 python3-venv python3-pip v4l-utils)." >&2
    exit 1
fi

exec python3 "${SCRIPT_DIR}/scripts/installer.py" "$@"
