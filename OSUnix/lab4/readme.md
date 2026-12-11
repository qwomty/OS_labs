# Сервис архивации gzip и подсчёта SHA-256

Микросервис пакетного сжатия файлов на Python (`FastAPI`) и `RabbitMQ`. Клиент загружает файлы через HTTP API, управляющий контейнер сохраняет их в общий том и ставит задачи в очередь, а масштабируемые `worker`-ы параллельно сжимают файлы в `gzip` и вычисляют контрольные суммы `SHA-256`.

```text
curl → API → RabbitMQ (очередь archive_tasks) → worker ×3 → том storage (/data)
```

## Архитектура

- **`rabbitmq`** (`rabbitmq:3.13-management-alpine`) — брокер сообщений с устойчивой очередью `archive_tasks` (`durable=True`, `delivery_mode=2`). Веб-интерфейс доступен на `127.0.0.1:15672`, состояние хранится в томе `rabbitmq-data`.
- **`api`** (`FastAPI` + `Uvicorn`) — принимает файлы на `127.0.0.1:8000`, сохраняет исходники и `meta.json` в общий том `storage`, публикует задачи в очередь с подтверждением доставки (`confirm_delivery`), отдаёт статус заданий и готовые архивы.
- **`worker`** — масштабируемый обработчик (по умолчанию 3 реплики). Забирает задачи по одной (`prefetch_count=1`), сжимает файлы, считает хеши и сохраняет результаты в том `storage`.

Контейнеры `api` и `worker` собраны на базе `python:3.12-slim`, работают под непривилегированным пользователем `app` (`UID/GID 10001`, `/usr/sbin/nologin`) и запускаются с `init: true` для корректной доставки сигналов. Порты опубликованы только на `127.0.0.1`.

## API

- `GET /health` — проверка доступности API (`200`, `{"status":"ok"}`).
- `POST /jobs?level=6` — загрузка одного или нескольких файлов (`multipart/form-data`, поле `files`, уровень сжатия `level` от `1` до `9`). Возвращает `202` и `{"job_id":"…","total_files":N}`.
- `GET /jobs/{job_id}` — статус задания (`done`, `processed`, `total`), время выполнения `elapsed_sec`, распределение задач по репликам `load_by_worker` и список готовых файлов с размерами и суммами `sha256_original`, `sha256_gzip`.
- `GET /jobs/{job_id}/files/{file_id}` — скачивание готового `.gz`-архива.

| Код | Причина |
|-----|---------|
| 404 | задание не найдено или архив ещё не готов |
| 422 | не переданы файлы или `level` вне диапазона `1..9` |
| 503 | RabbitMQ недоступен или не подтвердил публикацию (временные файлы задания удаляются) |

## Обработка задач и остановка

Воркер читает файл потоково блоками по 64 КиБ, сжимает его в `gzip` и одновременно считает `SHA-256` исходника, затем вычисляет `SHA-256` архива. Запись идёт во временные `.tmp`-файлы, после чего они атомарно переименовываются через `os.replace` (сначала `.gz`, затем `.json`), поэтому клиент не получит недописанный файл.

Подтверждение `basic_ack` отправляется после сохранения результата: при аварийном падении реплики брокер вернёт задачу в очередь другому воркеру. Некорректные сообщения сразу отбрасываются (`requeue=False`), для остальных ошибок выполняется одна повторная попытка (`not method.redelivered`).

По сигналам `SIGTERM` и `SIGINT` обработчик в `worker.py` выставляет флаг `stop_sig`. Воркер дожимает текущий файл, отправляет `basic_ack`, отписывается от очереди (`ch.cancel()`), закрывает соединение и выходит с кодом `0`. В `api` плавную остановку выполняет `uvicorn` (`--timeout-graceful-shutdown 15`). В `compose.yaml` задан `stop_grace_period: 20s`.

## Запуск

Понадобятся Docker Engine, Docker Compose v2, `curl` и `python3`.

```bash
docker compose up -d --build
docker compose ps
curl -fsS [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health)
```

После запуска `rabbitmq` переходит в статус `healthy`, а `api` и три реплики `worker` — в `running`.

## Проверка

Создать 12 тестовых файлов и отправить их на сжатие:

```bash
mkdir -p sample_files
python3 -c '
import base64, os
for i in range(1, 13):
    with open(f"sample_files/heavy_{i:02d}.txt", "wb") as f:
        f.write(base64.b64encode(os.urandom(6_000_000)))
'

ARGS=$(for f in sample_files/heavy_*.txt; do printf -- "-F files=@%s " "$f"; done)
JOB_ID=$(curl -fsS -X POST "[http://127.0.0.1:8000/jobs?level=9](http://127.0.0.1:8000/jobs?level=9)" $ARGS \
  | python3 -c "import sys, json; print(json.load(sys.stdin)['job_id'])")
```

Посмотреть отчёт и распределение нагрузки по воркерам:

```bash
curl -fsS "[http://127.0.0.1:8000/jobs/$JOB_ID](http://127.0.0.1:8000/jobs/$JOB_ID)" | python3 -m json.tool
```

Скачать архив и сверить контрольные суммы (`file_id` берётся из ответа выше):

```bash
curl -fsS "[http://127.0.0.1:8000/jobs/$JOB_ID/files/](http://127.0.0.1:8000/jobs/$JOB_ID/files/)<file_id>" -o downloaded.gz
sha256sum downloaded.gz
gunzip -c downloaded.gz | sha256sum
```

Масштабирование реплик на лету и проверка штатной остановки по `SIGTERM`:

```bash
docker compose up -d --scale worker=4 --no-recreate

W=$(docker compose ps -q worker | head -n 1)
docker stop "$W"
docker logs --tail 5 "$W"
docker inspect -f '{{.State.ExitCode}}' "$W"
```

## Остановка и очистка

```bash
docker compose stop       # остановить контейнеры
docker compose down       # удалить контейнеры и сеть, тома сохранятся
docker compose down -v    # удалить контейнеры, сеть и тома
rm -rf sample_files downloaded.gz
```