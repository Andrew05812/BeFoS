# Резервная копия и восстановление BeFoS

Том Docker — не резервная копия: это рабочий каталог того же диска того же хоста. Копия —
`pg_dump` в custom-формате плюс архив загруженных фотографий. Автоматического расписания в
репозитории нет; его настраивает владелец на хосте, потому что место и срок хранения копий —
решение эксплуатации, а не приложения. Копии не отправляются во внешние сервисы.

Ниже — процедура и результат проверки на локальном стенде. Проверено: создание копии,
восстановление в **отдельную** базу, `pg_restore --exit-on-error`, `alembic check` и сверка
отпечатка. Не проверено: восстановление поверх production и автоматическое расписание.

## 1. Снять копию

```bash
# база
docker exec befos_postgres sh -c \
  "pg_dump -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\" --format=custom --compress=6 -f /tmp/befos.dump"
docker cp befos_postgres:/tmp/befos.dump \
  "C:/backups/befos-$(date +%Y%m%d-%H%M%S).dump"

# фотографии (именованный том)
docker run --rm -v myapp_befos_uploads:/data:ro -v C:/backups:/out alpine \
  tar czf /out/uploads-$(date +%Y%m%d-%H%M%S).tgz -C /data .
```

Для локального кластера без Docker те же команды выполняются `pg_dump`/`pg_restore` с
`-h 127.0.0.1 -p 5433 -U postgres`.

Ожидаемо: дамп создан, `pg_restore --list` читает его без ошибок; архив фотографий не пуст,
если фотографии есть.

## 2. Проверить копию: drill в отдельной базе

```bash
export DUMP="C:/backups/befos-<timestamp>.dump"
export DRILL="befos_restore_drill"

docker exec befos_postgres sh -c \
  "dropdb -U \"$POSTGRES_USER\" --if-exists $DRILL && \
   createdb -U \"$POSTGRES_USER\" -O \"$POSTGRES_USER\" $DRILL"
docker cp "$DUMP" befos_postgres:/tmp/befos.dump
docker exec befos_postgres sh -c \
  "pg_restore -U \"$POSTGRES_USER\" -d $DRILL --no-owner --exit-on-error /tmp/befos.dump"
```

`--exit-on-error` обязателен: без него `pg_restore` печатает ошибку и продолжает, и нулевой код
выхода ничего не доказывает.

Проверить схему и отпечаток:

```bash
cd backend
DATABASE_URL="postgresql+asyncpg://$POSTGRES_USER:$POSTGRES_PASSWORD@localhost:5432/$DRILL" \
  alembic check

psql -h 127.0.0.1 -p 5432 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -X -q -P pager=off -f ops/backup_fingerprint.sql > source.txt
psql -h 127.0.0.1 -p 5432 -U "$POSTGRES_USER" -d "$DRILL" \
  -X -q -P pager=off -f ops/backup_fingerprint.sql > restored.txt
diff -u source.txt restored.txt
```

Ожидаемо: `pg_restore` exit 0; `alembic check` — «No new upgrade operations detected»;
`diff` пуст. Только после этого копия считается проверенной. После drill:
`dropdb --if-exists befos_restore_drill`.

## 3. Восстановление после потери данных

Это destructive-операция: остановить трафик и снять копию текущего состояния, даже если оно
битое.

```bash
docker compose stop backend
docker cp "$DUMP" befos_postgres:/tmp/befos.dump
docker exec befos_postgres sh -c \
  "dropdb -U \"$POSTGRES_USER\" --if-exists \"$POSTGRES_DB\" && \
   createdb -U \"$POSTGRES_USER\" -O \"$POSTGRES_USER\" \"$POSTGRES_DB\" && \
   pg_restore -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\" --no-owner --exit-on-error /tmp/befos.dump"
docker compose start backend
```

Затем `/health/ready` 200, `alembic current` = ожидаемой ревизии, отпечаток совпадает с копией,
`e2e_journey.py` проходит. Чего в копии нет: сообщений и аккаунтов, появившихся после её снятия;
это и есть потеря, которую нельзя устранить восстановлением.

## 4. Проверенный drill стадии 134

Локальный кластер PostgreSQL 17, порт 5433. Источник — `befos_test_32` (тестовая база с
пользовательскими доменами, созданная прогоном; в ней есть `analytics_daily`). Копия —
88 КБ, custom-формат.

- `pg_restore --no-owner --exit-on-error` в новую `befos_s134backup_dst` — **exit 0**;
- `backend/ops/backup_fingerprint.sql` на источнике и на восстановленной базе — по **53
  строки**, `diff -u` пуст (exit 0); в отпечатке совпали счётчики таблиц, включая
  `analytics_daily=1`;
- в этой тестовой базе нет `alembic_version` (её создаёт `Base.metadata`, не Alembic), поэтому
  отдельно снята и восстановлена база `befos_s134mig`, поднятая `alembic upgrade head`:
  `pg_restore` exit 0, `alembic check` — «No new upgrade operations detected»,
  `alembic_version = b9f2c7d4e6a1`, `analytics_daily` пуста.

Это доказывает, что копия читается, строки и схема восстанавливаются, а модель и ревизия
совпадают. Это не доказывает production-восстановление: расписания, off-host копии и
переключения трафика в этой стадии не было.

## 5. Ретенция

- Дампы и архивы фотографий хранить вне хоста приложения (владелец выбирает место); не в Git.
- Срок — по политике владельца; техническая рекомендация: не меньше 14 дней, с проверкой drill
  не реже раза в месяц.
- Старые копии удалять только по списку, не по маске в каталоге, где лежит что-то ещё.
- `analytics_daily` хранится 400 дней по умолчанию; это агрегаты без персональных данных и
  восстанавливаются вместе с базой.
