# Runbooks: что делать, когда BeFoS болит

Каждый случай содержит сигнал, команды для текущего проекта, ожидаемый результат и безопасный
откат. Команды для Docker-стенда предполагают имена из `docker-compose.yml`
(`befos_backend`, `befos_postgres`); для локального Windows-стенда PostgreSQL — порт 5433 и
каталог `C:/Users/Andre/befos_pgdata` (стенд проекта, не production).

Общее правило: сначала прочитать сигнал, потом трогать. Не удалять volumes, контейнеры и строки
базы «на всякий случай». Не выполнять destructive restore на пользовательской базе без
отдельного разрешения.

## 1. Backend не запускается

**Сигнал.** Контейнер в `restarting`/`unhealthy`, `/api/v1/health` не отвечает, в логах
`BeFoS backend starting` отсутствует или процесс завершился.

```bash
docker compose ps
docker inspect --format '{{json .State.Health}}' befos_backend
docker logs --tail 120 befos_backend
```

Ожидаемо: либо ошибка конфигурации (например, production отверг placeholder-секрет или
`MAIL_TRANSPORT=outbox`), либо миграция упала (случай 3), либо порт занят.

Безопасный откат: исправить переменную окружения и `docker compose up -d backend`; если виноват
новый образ — вернуть предыдущий тег/коммит, не удаляя volume базы. `docker compose down -v` не
использовать: он стирает данные.

## 2. PostgreSQL недоступен

**Сигнал.** `/api/v1/health/db` и `/health/ready` отвечают 503, `/health` продолжает 200,
`befos_db_up 0`, клиенты получают 503 + `Retry-After: 5`.

```bash
docker compose ps postgres
docker inspect --format '{{json .State.Health}}' befos_postgres
docker logs --tail 80 befos_postgres
PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -p 5432 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c 'select 1'
```

Если контейнер жив, а соединения нет: проверить диск (`df -h`, `docker system df`) и
`max_connections`. Если контейнер остановлен: `docker compose start postgres`, дождаться
`pg_isready`, затем `/health/ready` должен стать 200 без перезапуска backend — пул
восстанавливается сам. Не перезапускать backend «для порядка»: это не чинит базу.

Ожидаемо: 200 readiness и рост `befos_db_up` до 1 в течение одного скрейпа.

## 3. Миграция завершилась ошибкой

**Сигнал.** Backend не стартует, в логе `alembic upgrade head` с исключением; `/health` 200,
`/health/ready` 503; `alembic current` не равен head.

```bash
cd backend
alembic current
alembic heads
alembic history --verbose | head -40
alembic upgrade head
```

Перед повторной попыткой — резервная копия по [`BACKUP_RESTORE.md`](BACKUP_RESTORE.md). Если
ревизия частично применилась, PostgreSQL откатит её транзакционно (Alembic DDL в PostgreSQL
транзакционен), но проверить `alembic current` всё равно обязательно.

Безопасный откат: `alembic downgrade <предыдущая ревизия>` только если это заявлено в
документации ревизии и есть свежая копия; иначе восстановить копию в отдельную базу и
разбираться там. Не редактировать `alembic_version` руками.

## 4. Очередь доставки растёт

**Сигнал.** `/health/delivery` → `state=degraded`, `delivery.pending` ≥
`DELIVERY_DEGRADED_PENDING` или `oldest_pending_seconds` ≥
`DELIVERY_DEGRADED_OLDEST_SECONDS`; `befos_delivery_pending` растёт.

Сначала отличить норму от поломки: `pending` — это и получатель, который просто не открыл
приложение. Смотреть возраст, а не только число:

```sql
select status, count(*), min(now() - created_at) as oldest
from message_deliveries
group by status;
```

Если старейшая строка моложе порога — очередь жива, это офлайн-получатели. Если старше,
проверить работника (случай 5), затем `worker.last_error` и `worker.failures`.

```bash
curl -fsS http://localhost:8000/api/v1/health/delivery | python -m json.tool
docker logs --tail 120 befos_backend | grep -E 'delivery|worker|NOTIFY'
```

Безопасный откат: не удалять строки очереди. Доставка восстанавливается сверкой
`after_seq`; удаление `pending`-строк сделает вид, что очередь пуста, и скроет проблему.
Если рост вызван конкретным сбоем, исправить причину и дать обметке догнать.

## 5. Delivery worker не обрабатывает события

**Сигнал.** `state=degraded`, `worker.running=false` или `worker.listener=false`,
`befos_delivery_worker_running 0`.

```bash
curl -fsS http://localhost:8000/api/v1/health/delivery | python -m json.tool
docker logs --tail 200 befos_backend | grep -Ei 'listener|delivery|worker'
```

`worker.running=false` при `DELIVERY_WORKER_ENABLED=true` — цикл не поднялся: смотреть старт и
подключение к базе. `listener=false` при `running=true` — потерян LISTEN; обметка каждые
`DELIVERY_POLL_SECONDS` всё равно доставляет, это деградация, не потеря. Перезапуск backend
поднимает работника вместе с жизненным циклом; сообщения в PostgreSQL при этом не теряются.

Безопасный откат: `docker compose restart backend` (или остановить/запустить процесс). Убедиться,
что `/health/ready` 200 и `worker.running` стало 1.

## 6. WebSocket постоянно обрывается

**Сигнал.** Android показывает «Переподключаемся…», в логах частые `WS connected` /
`WS disconnected` / `WS send failed`, растёт `befos_ws_send_failures_total`.

```bash
docker logs --tail 200 befos_backend | grep -E 'WS |socket refused'
curl -fsS http://localhost:8000/metrics | grep befos_ws_
```

Проверить обратный прокси и `--timeout-keep-alive 75`: прокси с меньшим idle timeout рвёт сокет
раньше. Проверить, не отвечает ли handshake 403 (пара распалась/аккаунт удалён) — это не сеть, и
переподключение не поможет. `/health/ready` отделяет проблему базы от проблемы сокета.

Безопасный откат: вернуть предыдущую конфигурацию прокси/таймаута; не отключать проверку пары в
handshake, иначе сокет останется открытым в разговор, которого больше нет.

## 7. Закончилось место на диске

**Сигнал.** Ошибки записи PostgreSQL, `/health/ready` 503, `pg_isready` может отвечать, но
операции падают; `befos_db_up 0`.

```bash
df -h
docker system df
docker ps -s
```

Освобождать в таком порядке: старые дампы/архивы в `/tmp` контейнеров, неиспользуемые образы
(`docker image prune` — только образы без контейнеров), затем `VACUUM ANALYZE` горячих таблиц
при наличии свежей копии. Никогда не удалять файлы из `/var/lib/postgresql/data` вручную и не
делать `docker compose down -v`.

Ожидаемо: `df` показывает запас, `/health/ready` 200, `befos_db_up 1`. Если место не освободилось,
остановить некритичные процессы и расширить диск; базу не трогать.

## 8. Нужно восстановить БД из backup

Полная процедура и проверенный drill — в [`BACKUP_RESTORE.md`](BACKUP_RESTORE.md).

Коротко: новая пустая база → `pg_restore --exit-on-error` → `alembic check` → сверка
`backend/ops/backup_fingerprint.sql` → только потом переключение приложения. Восстановление
поверх работающей пользовательской базы — destructive, требует отдельного разрешения владельца и
остановки трафика. Перед ним снять копию текущего состояния.

```bash
pg_restore --exit-on-error --no-owner -d "$RESTORE_DB" "$DUMP"
alembic check
psql -d "$RESTORE_DB" -X -q -P pager=off -f backend/ops/backup_fingerprint.sql
```

Ожидаемо: `pg_restore` exit 0, `alembic check` — «No new upgrade operations detected», отпечаток
совпадает с источником. Если нет — не переключать приложение на эту копию.
