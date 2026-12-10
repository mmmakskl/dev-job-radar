# Контекст проекта для передачи работы

## Назначение

Dev Job Radar собирает вакансии из Telegram и опциональных источников,
отбрасывает нерелевантные тексты и резюме кандидатов, классифицирует через
Mistral и сохраняет подтверждённые результаты в общем реестре SQLite.
Candidate Bot, Mini App и админ-панель читают личные и операторские проекции
реестра. Для подтверждённых Go-вакансий доступны общий канал и необязательный
экспорт в полный и краткий Google Sheets-листы. Дополнительно работают
консервативная группировка репостов, Premium Search по публичным
Telegram-постам, официальный Threads API и локальный поиск опубликованных
карточек.

Основная бизнес-логика находится в
`src/tg_vacancy_bot/pipeline/processor.py` (`VacancyProcessor`). Она общая для
live и history Telegram-потоков. Любое расширение источников должно сохранять
эту общность, а не копировать правила фильтрации, дедупликации, сохранения и
публикации.

## Стек

| Область | Технологии |
|---|---|
| Приложение | Python 3.12, asyncio |
| Telegram ingestion и поиск | Telethon, пользовательская Telegram session |
| Анализ | Mistral API через OpenAI Python SDK, строгие схемы и prompts |
| Экспорт | Google Sheets через gspread и Google Auth |
| Админ-интерфейс | FastAPI, Uvicorn, Next.js static export |
| Локальное состояние | JSONL и SQLite с WAL/locking там, где требуется |
| Проверки | pytest, Ruff, Black, Make |

## Основные каталоги

```text
src/tg_vacancy_bot/
  pipeline/        общая обработка, prefilter, fingerprints, exact dedupe
  registry.py      общий реестр анализа, источников и совпадений
  telegram/        Telethon sources/links, Bot API и Candidate storage
  llm/             Mistral client, strict schemas и prompts
  storage/         Google Sheets и группы репостов
  premium_search/  существующие Premium runs, store, service, analyzer и tracks
  search/          общий поиск: настройки, очередь в admin SQLite, worker и личный UI
  threads/         официальный HTTP-адаптер и классификация текстовых постов
  admin/           FastAPI control plane, настройки, действия и telemetry
scripts/           запускаемые entry points
web/               Next.js админ-панель и Candidate Mini App
tests/             изолированные pytest-тесты
docs/              технические документы
```

## Запуск и проверка

```bash
make init
make auth
make run
make history
make candidate-bot
make discover
make sync-channels
make check
make lint
make format-check
```

Для прямого запуска требуется `PYTHONPATH=src`; основные команды —
`scripts/run_live.py`, `scripts/parse_history.py`, `scripts/run_candidate_bot.py`,
`scripts/auth.py`, `scripts/discover_channels.py` и
`scripts/sync_channels.py`. `scripts/test_userbot.py` — интерактивная
проверка с доступом к Telegram, не offline CI-тест.

## Текущая обработка

`run_live.py` принимает новые сообщения Telethon, помещает их в ограниченную
очередь и последовательно вызывает `VacancyProcessor.process_message`.
`parse_history.py` использует тот же processor для исторических сообщений.
Processor применяет keyword/profile prefilter, отправляет подходящий текст в
Mistral и сохраняет анализ, источник и подтверждённые совпадения в общем
Candidate Registry. Личная лента читает совпадения текущей версии активного
профиля; сохранённые карточки и действия кандидата остаются отдельными
персональными данными. Профильный Premium Search записывает строго принятые
результаты в общий реестр, но сам по себе не запускает Sheets export, общую
Go-публикацию или личную доставку. Операторский поиск сохраняет отдельные
preview/save/publish-действия.

Принятое [решение от 2026-12-11](CANDIDATE_BOT_MULTIDIRECTION_PLAN.md#принятое-решение-по-экспорту-go-в-google-sheets-2026-12-11)
делает Go Sheets необязательной проекцией с одной попыткой отправки на уровне
приложения и без автоматического повтора. Неудача Sheets не блокирует сбор,
реестр, exact dedupe, публикацию, Candidate-ленту и доставку; её результат
отражается отдельным статусом и телеметрией. Изменение кода для этого правила
выполняется отдельно от данного документа.

`telegram/sources.py` содержит работу с Telegram-источниками. Список
активных источников берётся из admin SQLite; discovery и folder sync обновляют
его metadata. Стабильный Telegram vacancy ID строится из канала и ID сообщения,
а прямые links обеспечиваются `telegram/links.py`.

## Premium Search

Premium Search расположен в `src/tg_vacancy_bot/premium_search/`. Его API и
навигация выключены, пока `PREMIUM_GLOBAL_SEARCH_ENABLED=false`. При включении
админ-панель через FastAPI создаёт runs и ручные действия в
`premium_search.sqlite3`; `PremiumSearchService` исполняется внутри live
процесса и использует его Telethon session.

Результаты обычного Premium Search проходят prefilter/analyzer/ranking. Режим
`catalog` анализирует сообщения по снимку активного профиля, сохраняет только
строго принятые совпадения через `VacancyProcessor` в общий Candidate Registry
и пытается присоединиться к источнику через ту же Telethon-сессию live worker.
Недельной квоты приложения нет; внешняя бесплатная квота Telegram и FloodWait
сохраняются без автоматического списания Stars. Профильный режим чередует
короткие варианты названия роли и ограничен 10 000 сообщениями суммарно,
50 принятыми вакансиями, 20 минутами и периодом 1–7 дней. Общий префильтр
вакансии и текстовые критерии профиля применяются до Mistral.

## Хранилища и их владельцы

| Данные | Расположение по умолчанию | Владелец/назначение |
|---|---|---|
| Админ-настройки, источники, actions, telemetry, общие search runs/results/лимиты | `data/admin/admin.sqlite3` | Admin control plane и live worker |
| Premium runs и результаты | `data/premium_search.sqlite3` | Premium Search store/worker |
| Реестр анализа/источников, Candidate-карточки, архив, профили и доставки | `data/candidate_bot.sqlite3` | Ingestion пишет общий анализ; Bot API worker — личные данные |
| Группы репостов | `data/vacancy_groups.sqlite3` | Основной pipeline |
| Exact dedupe state | `data/state.jsonl` | Постоянные ключи источников и временные хеши текста; не статус Sheets |
| In-flight claims | `data/state.jsonl.claims.sqlite3` | Конкурентная защита pipeline |
| Необязательная Go-проекция | Google Sheets | Полный и краткий листы вакансий; ошибка отражается отдельно |
| Авторизация Telegram | `<SESSION_NAME>.session` или путь в `DATA_DIR` | Только Telethon client |

`DATA_DIR` и специальные переменные путей могут менять расположение. Не
коммитить `.env`, `credentials.json`, session-файлы, API-ключи, chat IDs,
экспортированные вакансии и локальные базы данных.

## Ограничения совместимости

- Telethon session не допускает конкурентного использования несколькими
  процессами. Live worker остаётся её владельцем; Premium Search зависит от
  него. Перед history или sync с тем же `SESSION_NAME` live нужно остановить.
- Exact dedupe: постоянные Telegram links и vacancy IDs, плюс TTL для
  SHA-256 нормализованного текста. Это поведение нельзя менять неявно.
- Go Sheets: ровно одна попытка отправки на уровне приложения для каждого
  экспорта, без автоматического повтора. Ошибки и частичный/неопределённый
  результат видны в статусе и безопасной телеметрии, но не меняют состояние
  реестра, dedupe и личной выдачи. При сетевой неопределённости удалённая запись
  могла состояться; отсутствие транспортных дубликатов не гарантируется.
- Группировка репостов отдельна от exact dedupe и должна оставаться
  консервативной: ложное объединение хуже пропуска репоста.
- Локальный Telegram-поиск в админ-панели читает опубликованные
  title/company/summary из Candidate cache; старые Sheets-only записи
  недоступны. Личный Candidate Bot предоставляет профильную выдачу и профильный Premium search по `CANDIDATE_BOT_ALLOWED_USER_IDS`.
- Admin API управляет настройками, источниками и jobs, но не владеет Telethon
  session и не выполняет поиск напрямую.

## Ориентир для следующего архитектурного этапа

Общий source-neutral registry интегрирован в Candidate SQLite; принятые решения
зафиксированы в [Candidate plan](CANDIDATE_BOT_MULTIDIRECTION_PLAN.md). Общий поиск
и Threads добавлены поверх существующих хранилищ и workers без обязательного
предварительного рефакторинга. Telegram ID, Premium-история и личные
Candidate-действия сохраняются; два листа Sheets остаются необязательной
Go-проекцией, а Threads ID — `threads:<id>`.


## Исторический снимок: общий поиск (15 сентября 2026)

`search/service.py` исполняет независимые задания Telegram/Premium/Threads в
существующем live-процессе; admin ставит задания.
`search/store.py` добавляет таблицы runs, результатов, действий и лимитов в
существующую admin SQLite, а не создаёт новую основную базу вакансий. Локальный
Telegram-поиск читает только опубликованные карточки Candidate cache и не
сканирует Sheets. Premium подключён через существующие store/service: прежний
раздел `/premium-search`, API, история и тесты сохранены.

Threads выключен по умолчанию. Его официальный `keyword_search` использует
пользовательский токен `threads_basic` + одобренный `threads_keyword_search`.
Без approved public-search scope доступны только свои посты. Параметры доступа,
все девять `THREADS_*` переменных, диапазоны, ручное получение/обновление токена
и ссылки Meta приведены в [README](../README.md#доступ-к-официальному-threads-api).
Токен не показывается в UI/логах. OAuth server, scraping, OCR и ATS crawling
не реализованы. Языковой и географический фильтр Meta отсутствуют; ru/en/und
определяются локально. Правила отсекают очевидные неподходящие тексты, Mistral
обрабатывает неоднозначные.

Фоновые Go-запросы создаются внутри live-процесса раз в шесть часов и работают
в preview; `THREADS_COLLECTION_INTERVAL_HOURS=0` отключает их. По умолчанию
локальный бюджет — 1000 запросов/сутки против максимальных 2200 у Meta.
Админ `/search` предлагает preview/save/save_publish, независимые статусы,
частичные результаты, историю, новый запуск при обновлении и подтверждённые
действия. Личный Candidate Bot ставит ограниченные owner-scoped catalog runs в существующую Premium очередь; принятые результаты сохраняются в общий Registry. Отсутствие Threads credentials
не блокирует другие источники.

### Карта добавленных и изменённых файлов

- Источник и анализ: новые `src/tg_vacancy_bot/threads/{source,rules}.py` и
  `src/tg_vacancy_bot/search/terms.py` — официальный API, нормализация,
  курсоры/retry и варианты запросов.
- Общая очередь и исполнение: новые `src/tg_vacancy_bot/search/{settings,store,service}.py`;
  интеграция в `scripts/run_live.py`, `scripts/run_candidate_bot.py`,
  `src/tg_vacancy_bot/admin/api.py` и `telegram/candidate_bot.py`.
- Публикация: `pipeline/processor.py` использует существующее сохранение с
  явным ID Threads; `telegram/candidate_notifier.py` и
  `telegram/vacancy_channel_formatter.py` формируют карточку с исходной ссылкой.
- Веб: новые `web/components/search-panel.tsx`, `search-panel.test.tsx`,
  `search-navigation.test.tsx`, `web/lib/search-api.test.ts`; дополнения в
  `web/app/page.tsx`, `web/app/styles.css`, `web/lib/api.ts`.
- Тесты: `tests/test_threads_source.py`, `test_threads_rules.py`,
  `test_candidate_integration.py`, `test_catalog_search_integration.py`,
  `test_registry.py` и проверки store/service/API общего поиска;
  регрессии существующих Telegram/Premium/publication сценариев.
- Документация и настройки: `.env.example`, `README.md`, этот контекст и
  `ARCHITECTURE_PLAN.md`.

Проверки: `make check`, `make lint`, `make format-check`, `make web-check`.
Обычные тесты используют моки без внешних API; `make smoke` остаётся отдельным
Telegram connectivity test. Публичный Threads smoke без credentials не
выполнялся. Ручной smoke — только отдельное non-production окружение, одобренный
токен и preview с небольшим лимитом; он описан в README.
