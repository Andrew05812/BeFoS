# Наблюдаемость BeFoS

Документ описывает то, что действительно реализовано в дереве после стадии 134. Числа и
маршруты ниже — не пожелание: каждый назван проверкой или артефактом в
[`VERIFICATION.md`](VERIFICATION.md), а всё непроверенное вынесено в раздел «Границы».

Наблюдаемость разделена на четыре независимые вещи. Их нельзя подменять одну другой:

| Направление | Вопрос | Где живёт |
|---|---|---|
| Health | процесс жив, готов ли он принимать пользовательские запросы, жива ли зависимость | `/api/v1/health`, `/health/db`, `/health/ready`, `/health/delivery` |
| Metrics | сколько запросов, ошибок, сколько ждёт очередь, какова задержка | `/metrics` (Prometheus text 0.0.4) |
| Structured logs | что случилось в конкретном запросе и как его найти | stdout backend, JSON в production |
| Product analytics | сколько людей прошли шаг, без имён | таблица `analytics_daily`, `/api/v1/health/analytics` |

Логи не заменяют метрики: количество запросов и задержка считаются в реестре, а не парсятся
из строк. Health не заменяет метрики: проба отвечает «да/нет», распределение и тренд — в
`/metrics`. Продуктовая аналитика не содержит ни тела переписки, ни ответов тестов, ни id.

## 1. Health, readiness и liveness

| Endpoint | Что означает | Код | Тело |
|---|---|---|---|
| `GET /api/v1/health` | процесс backend отвечает | всегда 200 | `status`, `app`, `environment` |
| `GET /api/v1/health/db` | соединение с PostgreSQL берётся и `SELECT 1` отвечает | 200 / 503 | `status`, `database` |
| `GET /api/v1/health/ready` | приложение готово принимать трафик: та же проверка с бюджетом 2 с | 200 / 503 | `status`, `state`, `database` |
| `GET /api/v1/health/delivery` | очередь доставки и работник этого процесса | 200 / 503 | `state`, `delivery`, `worker` |

`/health` не зависит от базы намеренно: если контейнер перезапускать при недоступном
PostgreSQL, рестарт не вернёт базу, а шум увеличит. Docker healthcheck смотрит на `/health`;
алерт — на `/health/ready` и `/health/delivery`.

`/health/db`, `/health/ready` и `/health/delivery` имеют отдельный потолок опроса (60 запросов
в минуту на адрес), чтобы монитор не выел пул соединений. Тело 503 не содержит текста драйвера,
SQL, traceback, host/user/пароля.

Состояния доставки:

| `state` | Когда | Что делать |
|---|---|---|
| `healthy` | база отвечает, работник запущен (если включён), очередь ниже порогов | ничего |
| `degraded` | `pending` ≥ `DELIVERY_DEGRADED_PENDING` или старейшее ожидание ≥ `DELIVERY_DEGRADED_OLDEST_SECONDS`; либо работник/слушатель не запущен при `DELIVERY_WORKER_ENABLED=true` | [`RUNBOOKS.md`](RUNBOOKS.md), случай 4 или 5 |
| `unavailable` | база не читается, ответ 503 | [`RUNBOOKS.md`](RUNBOOKS.md), случай 2 |

Пороги — настройки, а не константы в коде:

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `DELIVERY_DEGRADED_PENDING` | 100 | сколько `pending`-строк считается уже не нормой |
| `DELIVERY_DEGRADED_OLDEST_SECONDS` | 300 | сколько секунд старейшая строка может ждать |
| `DELIVERY_POLL_SECONDS` | 5 | верхняя граница задержки при потерянном `NOTIFY` |
| `ANALYTICS_RETENTION_DAYS` | 400 | срок хранения суточных агрегатов |

`degraded` — это 200: сервис принимает сообщения, но очередь или работник требуют внимания.
`unavailable` — 503: без базы ответить нечем. Ни один из этих кодов не означает «доставлено»:
доставка подтверждается только ack устройства получателя.

## 2. Метрики

`GET /metrics` отдаёт Prometheus text exposition. Защита:

- задан `METRICS_TOKEN` → нужен `X-Metrics-Token: <token>` или `Authorization: Bearer <token>`;
  неверный или отсутствующий токен — 401;
- токен не задан и `ENVIRONMENT` не production → маршрут открыт для локального стенда;
- токен не задан и production → 404, маршрут не существует для вызывающего.

Токен сравнивается в постоянное время. Сам скрейп не попадает в HTTP-метрики и не пишет
access-строку в INFO, иначе монитор становился бы самым шумным клиентом.

Скрейп отвечает и о самом процессе: `befos_build_info` (gauge, label `component`) — «1» у того
процесса, который отвечает прямо сейчас. Серия, обрывающаяся до нуля, отличает упавший процесс
от просто пустого ответа, поэтому метрика есть всегда, а не после первого события.

### 2.1. HTTP

| Метрика | Тип | Labels | Источник |
|---|---|---|---|
| `befos_http_requests_total` | counter | `method`, `route`, `status` | ASGI middleware, каждый HTTP-запрос |
| `befos_http_request_duration_seconds` | histogram | `method`, `route` | тот же middleware, секунды |
| `befos_http_server_errors_total` | counter | `method`, `route`, `status` | ответы 5xx |
| `befos_http_client_errors_total` | counter | `method`, `route`, `status` | ответы 4xx |
| `befos_http_timeouts_total` | counter | `method`, `route` | ответы 504 |
| `befos_http_requests_in_flight` | gauge | — | сейчас в обработке |
| `befos_business_errors_total` | counter | `scenario`, `status` | 4xx/5xx ключевых сценариев |

`route` — шаблон маршрута (`/api/v1/users/{user_id}`), а не фактический путь. UUID, числа и
длинные сегменты в запасном пути сворачиваются в `{id}`. В labels никогда не попадают email,
user/match/message id, IP, тело запроса или токен. Реестр ограничен `MAX_SERIES = 2000`;
лишняя серия отбрасывается и считается в `befos_metrics_series_dropped_total`.

Сценарии бизнес-ошибок: `registration`, `email_confirmation`, `account_recovery`, `discovery`,
`invitations`, `waitlist`, `matches`, `messages`, `delivery_ack`, `read_receipt`, `blocks`,
`plans`. Последние два — со Stage 135: их списки получили страницу, и отказ ссылки на этой
странице (`422 broken_page_link`) теперь читается как продуктовый ответ, а не как чей-то
некорректный запрос. Это статические
имена, а не URL.

### 2.2. PostgreSQL и пул

| Метрика | Тип | Источник |
|---|---|---|
| `befos_db_up` | gauge 0/1 | `SELECT 1` на скрейпе, бюджет 2 с |
| `befos_db_latency_seconds` | gauge | время этой проверки |
| `befos_db_pool_checked_out` | gauge | `engine.pool.checkedout()` |
| `befos_db_pool_size` | gauge | `engine.pool.size()` |
| `befos_db_pool_overflow` | gauge | `engine.pool.overflow()` |
| `befos_db_pool_checked_in` | gauge | `engine.pool.checkedin()` |
| `befos_db_probe_failures_total` | counter | неудачные скрейпы |
| `befos_db_checkout_failures_total` | counter | запрос не получил соединение |
| `befos_db_connection_dropped_total` | counter | сервер закрыл соединение, пул повторил выдачу |

Статистика базы читается один раз на скрейп, не на пользовательский запрос. При недоступной
базе `/metrics` всё равно отвечает 200: `befos_db_up 0` — это сигнал, а не сбой монитора.

### 2.3. Доставка сообщений

| Метрика | Тип | Источник / смысл |
|---|---|---|
| `befos_delivery_pending` | gauge | `message_deliveries.status='pending'`, вся база |
| `befos_delivery_oldest_pending_seconds` | gauge | возраст старейшей `pending`-строки |
| `befos_delivery_delivered_rows` | gauge | строки, подтверждённые устройством |
| `befos_delivery_read_rows` | gauge | строки, прочитанные получателем |
| `befos_delivery_cancelled_rows` | gauge | отозванные строки |
| `befos_delivery_retried_rows` | gauge | строки, которым кадр отправляли больше одного раза |
| `befos_delivery_replayed_messages_total` | gauge | сумма `replay_count`: сверка вернула строку повторно |
| `befos_delivery_replayed_rows` | gauge | сколько строк `message_deliveries` ушло в повторную отдачу |
| `befos_delivery_reused_client_ids_total` | gauge | повторные отправки с тем же `client_msg_id` |
| `befos_delivery_worker_running` | gauge | работник этого процесса запущен |
| `befos_delivery_listener_running` | gauge | LISTEN-соединение этого процесса держится |
| `befos_delivery_sweeps_total` | gauge | проходы обметки этого процесса |
| `befos_delivery_frames_total` | gauge | кадры, отданные сокетам этого процесса |
| `befos_delivery_notifies_total` | gauge | обработанные `NOTIFY` этого процесса |
| `befos_delivery_worker_failures_total` | gauge | неудачные проходы этого процесса |
| `befos_delivery_acks_total` | counter | подтверждения доставки, обработанные процессом |
| `befos_delivery_reads_total` | counter | новые receipts, записанные процессом |
| `befos_delivery_created_to_delivered_seconds` | histogram | от `created_at` строки до ack, процесс |
| `befos_delivery_delivered_to_read_seconds` | histogram | от ack до receipt, процесс |

Очередь и возраст — из PostgreSQL и потому общие для кластера. Счётчики работника, ack, receipt
и гистограммы — per-process since start: после перезапуска они начинаются заново. Это написано
и в ответе `/health/delivery` (`worker`), и здесь; выдавать их за кластерные нельзя.
`attempts` не равен «доставлено»: он растёт, когда кадр записан в живой сокет, а закрывает
строку только ack получателя.

### 2.4. WebSocket

| Метрика | Тип | Смысл |
|---|---|---|
| `befos_ws_connections_active` | gauge | открытые сокеты этого процесса |
| `befos_ws_connections_total` | counter | сколько сокетов открыто с запуска процесса |
| `befos_ws_refusals_total{reason}` | counter | отказы handshake: `handshake_limit`, `token`, `pair_state` |
| `befos_ws_send_failures_total` | counter | кадр не удалось записать в сокет |

Сервер не считает «переподключения»: без клиентского идентификатора он не отличает новый
визит от возврата после обрыва. `connections_total` минус `connections_active` — это закрытые
соединения, а не люди. Клиентский счётчик переподключений живёт на устройстве (раздел 5) и
никуда не отправляется.

## 3. Пороги и правила для совместимого мониторинга

Ни один внешний alerting-провайдер не подключён. Ниже — правила, которые оператор может
положить в Prometheus/Alertmanager или в свой совместимый сборщик. Это подготовленная
конфигурация, а не работающая отправка уведомлений.

```yaml
groups:
  - name: befos
    rules:
      - alert: BefosBackendDown
        expr: up{job="befos-backend"} == 0
        for: 1m
      - alert: BefosDatabaseDown
        expr: befos_db_up == 0
        for: 1m
      - alert: BefosServerErrorRate
        expr: sum(rate(befos_http_server_errors_total[5m])) / clamp_min(sum(rate(befos_http_requests_total[5m])), 0.001) > 0.02
        for: 5m
      - alert: BefosSlowRequests
        expr: histogram_quantile(0.95, sum(rate(befos_http_request_duration_seconds_bucket[5m])) by (le)) > 1
        for: 10m
      - alert: BefosDeliveryQueueGrowing
        expr: befos_delivery_pending > 100 or befos_delivery_oldest_pending_seconds > 300
        for: 5m
      - alert: BefosDeliveryWorkerStopped
        expr: befos_delivery_worker_running == 0
        for: 2m
      - alert: BefosWebSocketFailures
        expr: rate(befos_ws_send_failures_total[5m]) > 1
        for: 5m
      - alert: BefosDiskLow
        expr: node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"} < 0.10
        for: 10m
```

Пороги объяснимы, но не выдаются за SLA: 100 строк и 300 секунд — стартовые значения для
продукта, у которого ещё нет измеренной нагрузки. Их следует пересмотреть после первых
реальных суток. `node_filesystem_*` появится только если мониторинг собирает метрики хоста;
в самом приложении места на диске нет — это ручная проверка (`df`, `docker system df`).

Что сигнализируется автоматически: недоступность backend (`up`), база (`befos_db_up`), доля
5xx, latency, очередь и работник, ошибки сокета. Что требует ручной проверки: место на диске,
расхождение миграций (`alembic check` запускается в CI и вручную), реальное состояние
конкретного сообщения (SQL в `OPERATIONS.md`).

## 4. Structured logs

В production (`ENVIRONMENT=production`, `LOG_FORMAT=auto`) каждая строка — один JSON-объект:

```json
{"timestamp":"2026-12-05T21:25:06.123456+00:00","level":"INFO","service":"befos-backend",
 "environment":"production","logger":"befos.access","request_id":"966eae4993af493e",
 "event":"request GET /api/v1/users/me -> 401 in 3.2 ms","event_name":"http_request",
 "method":"GET","route":"/api/v1/users/me","status":401,"duration_ms":3.2}
```

Поля: `timestamp`, `level`, `service`, `environment`, `logger`, `request_id`, `event`; для
HTTP-строки дополнительно `event_name`, `method`, `route`, `status`, `duration_ms`. Traceback
пишется только в серверный лог (`traceback`), никогда в ответ API. В development формат
остаётся читаемыми строками; `LOG_FORMAT=json` или `LOG_FORMAT=text` выбирают явно.

`X-Request-Id` принимается от клиента только как один печатный ASCII-токен до 64 символов,
иначе генерируется свой. Один id связывает access-строку, ошибку обработчика и ответ. Тело
сообщения, email, профиль, access/refresh-токены, коды приглашения и восстановления,
push-токены, `Authorization` и строка подключения в лог не попадают; фильтр вырезает
`token=`, `password=`, `secret=`, `authorization=` и их JSON-формы.

`/health` логируется на DEBUG, остальные запросы — INFO, запрос дольше `SLOW_MS = 1000` мс —
WARNING `slow request`. JSON-форматтер не добавляет полей, которых у записи нет.

## 5. Product analytics

Журнал событий остаётся в логе (`analytics event=… dimensions=…`), но идентификатор аккаунта в
строку больше не пишется. Второй, устойчивый слой — таблица `analytics_daily`:

```
day date | event varchar(64) | dimensions varchar(200) | count bigint | updated_at timestamptz
PRIMARY KEY (day, event, dimensions)
```

Один `INSERT … ON CONFLICT DO UPDATE` на событие. `dimensions` — канонический набор
`key=value` из закрытого словаря: `invite_applied`, `cards`, `matched`, `valid`, `via`, `reason`,
`audience`, `nearby`, `someone_preparing_here`, `can_widen_filters`, `waitlist_joined`, `count`,
`categories`, `kind`. Всё остальное отбрасывается: id пользователя, match, message, email, город,
тело сообщения, ответ теста в таблицу не попадают. Строки не привязаны к человеку, поэтому:

- удаление аккаунта не требует удалять аналитику — там нет ничего, что указывает на аккаунт;
- «конверсия» здесь — отношение **счётчиков событий**, а не когорта уникальных людей. Документ
  не выдаёт её за воронку с уникальными пользователями; для такой воронки понадобился бы
  псевдонимный ключ, которого в этой стадии сознательно нет.

Срок хранения — `ANALYTICS_RETENTION_DAYS` (по умолчанию 400). Раз в сутки первый пишущий путь
в процессе удаляет строки старше срока; PK начинается с `day`, поэтому удаление идёт по
индексу.

Правовое основание, согласие и сроки — предмет решения владельца и проверки юристом. Код
минимизирует данные и не передаёт их внешним сервисам; это техническая мера, а не юридическое
заключение.

Чтение агрегатов: `GET /api/v1/health/analytics?days=30` (1..400). Доступ — тот же
`METRICS_TOKEN`; в production без токена маршрут 404. Ответ:
`{"status":"ok","window_days":30,"events":[{"event":"registration_completed","count":1}]}`.

## 6. Android diagnostics

`ClientDiagnostics` (пакет `app.befos.core.diagnostics`) держит в памяти устройства счётчики:
`requests`, `successes`, `networkFailures`, `serverErrors`, `clientErrors`, `decodeFailures`,
`averageMs`, `slowestMs`, `socketConnects`, `socketDrops`, `syncFailures`, `sendFailures`.

Пишут только сетевой слой и сокет-цикл. Счётчики никуда не отправляются, не содержат id, адреса
или текста и не показываются в пользовательском интерфейсе. Это основа для будущего
диагностического экрана или экспорта с явным согласием; crash reporting в этом дереве нет и не
имитируется. Пользователю по-прежнему показываются продуктовые сообщения, а не stack trace.

## 7. Границы

- Внешний мониторинг и Alertmanager не подключены; правила выше — подготовленный экспорт,
  а не работающая доставка уведомлений.
- При нескольких процессах backend HTTP/WS-метрики и счётчики работника — только этот процесс;
  очередь и возраст старейшей строки — общие (PostgreSQL).
- Метрики latency доставки — per-process since start; после перезапуска гистограммы пусты.
- Место на диске и расхождение миграций требуют ручной проверки (или метрик хоста, которых
  приложение не собирает).
- Android-диагностика не отправляется и не отображается; это локальная основа, не телеметрия.
- Продуктовая аналитика не строит уникальные когорты и не содержит персональных данных.
