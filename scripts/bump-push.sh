#!/usr/bin/env bash
set -euo pipefail
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
[ "$BRANCH" = "main" ] || { echo "Нужна ветка main (сейчас $BRANCH)" >&2; exit 1; }
git diff --cached --quiet || { echo "Есть staged-изменения" >&2; exit 1; }
CUR="$(tr -d '[:space:]' < VERSION)"
[[ "$CUR" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]] || { echo "Плохой VERSION: $CUR" >&2; exit 1; }
NEW="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}.$((BASH_REMATCH[3] + 1))"
printf '%s\n' "$NEW" > VERSION
git add VERSION
git commit -m "chore(version): bump to ${NEW}"
git push origin main || git -c http.version=HTTP/1.1 push origin main
echo "Отправлено: VERSION=${NEW}"
