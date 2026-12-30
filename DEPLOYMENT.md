# Размещение на общем VPS

Проект работает в `/home/aleksei/leha-telegram-moderator`. SSH-псевдоним владельца: `shtorm`, порт SSH — `2222`. Ключи, пароль и токен Telegram не хранятся в репозитории.

## Правила сервера

- Каждый проект работает в Docker и имеет понятные имена контейнеров и volumes.
- HTTP-сервисы используют общий Traefik и сеть `traefik-public`; дополнительные порты через firewall не открываются.
- Этому боту входящий HTTP не нужен: порты не опубликованы, `traefik.enable=false`, отдельная сеть Compose.
- Контейнер: `leha-telegram-moderator`; volume: `leha-telegram-moderator-data`.
- Лимиты: 128 МиБ RAM, 0,25 CPU, 64 процесса; запуск от пользователя `bot`.
- Сохранение логов Docker отключено, `DEBUG_MESSAGE_PAYLOAD=0`, `LOG_LEVEL=CRITICAL`.
- Чужие контейнеры, Traefik, firewall и системные службы не изменять. Не запускать глобальные команды очистки Docker.

При временных ошибках сети, 5xx и ограничении Telegram удаление повторяется до трёх раз. Пауза Telegram учитывается, если она не превышает 30 секунд; более длительная пауза не блокирует обработку очереди. Постоянные ошибки прав не повторяются. «Проверить права» показывает количество восстановленных удалений и последнюю неустранённую ошибку с текущего запуска. Эти сведения хранятся только в памяти, без содержимого сообщений и записи на диск.

## Обновления

Код можно хранить и обновлять через GitHub. `.env` и база остаются на сервере и не входят в Git. Перед обновлением выполняются `python3 -m unittest -q` и `docker compose config --quiet`.

После настройки Git checkout на сервере обновление выполняется в каталоге проекта:

```bash
git pull --ff-only
docker compose up -d --build bot
```

Проверка без чтения секретов:

```bash
docker compose ps
docker stats --no-stream leha-telegram-moderator
docker inspect --format 'status={{.State.Status}} restarts={{.RestartCount}} oom={{.State.OOMKilled}} logs={{.HostConfig.LogConfig.Type}}' leha-telegram-moderator
```

Не запускать второй экземпляр бота локально с тем же токеном. Не использовать `docker compose down -v`: это удалит volume с настройками и статистикой.

## Резервная копия SQLite

Исходная копия перед переносом находится в `backups/before-vps.sqlite3` на VPS. Для новых резервных копий использовать SQLite backup API, а не копирование активного файла без WAL. База расположена внутри volume по пути `/app/data/moderator.sqlite3` в контейнере. Резервные копии не коммитятся.
