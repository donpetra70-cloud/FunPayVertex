#!/usr/bin/env bash
# Обновление / откат FunPayVertex на VPS из GitHub.
#
#   ./update.sh            — обновиться до последней версии (origin/master)
#   ./update.sh v1.0.0     — перейти на конкретную версию: тег или хеш коммита (откат)
#   ./update.sh --list     — показать доступные версии и текущую
#
# Трогает только файлы кода из репозитория. configs/, storage/, logs/, venv/
# в .gitignore — скрипт их не меняет и не удаляет.
# ВАЖНО: откат возвращает код, но не базу storage/aca.db — если новая версия
# меняла схему БД, перед обновлением сделайте копию файла базы.
set -euo pipefail
cd "$(dirname "$0")"

PM2_APPS="vertex vertex-dumper"

git fetch --quiet --tags --prune origin

if [ "${1:-}" = "--list" ]; then
    echo "Сейчас:  $(git describe --tags --always)"
    echo "Версии (теги):"
    git tag --sort=-creatordate | head -20
    echo "Последние коммиты origin/master:"
    git log --oneline -10 origin/master
    exit 0
fi

target="${1:-origin/master}"

if ! git rev-parse --verify --quiet "${target}^{commit}" >/dev/null; then
    echo "Версия '${target}' не найдена. Список: ./update.sh --list" >&2
    exit 1
fi

# Правки кода прямо на сервере были бы затёрты — останавливаемся и показываем их.
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "На сервере есть несохранённые правки в файлах кода — обновление отменено:" >&2
    git status --short --untracked-files=no >&2
    exit 1
fi

before="$(git rev-parse HEAD)"
after="$(git rev-parse "${target}^{commit}")"

if [ "$before" = "$after" ]; then
    echo "Уже на этой версии: $(git describe --tags --always)"
    exit 0
fi

git checkout --quiet -B master "$after"

if ! git diff --quiet "$before" "$after" -- requirements.txt; then
    echo "requirements.txt изменился — обновляю зависимости..."
    ./venv/bin/pip install --quiet -r requirements.txt
fi

# shellcheck disable=SC2086
pm2 restart $PM2_APPS

echo
echo "Было:  $(git describe --tags --always "$before")"
echo "Стало: $(git describe --tags --always "$after")"
echo "Вернуть как было: ./update.sh ${before:0:7}"
