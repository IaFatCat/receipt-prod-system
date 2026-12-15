# receipt-prod-system: агент перевірки чеків як production-сервіс (ДЗ 4, «Hardened Production System»)

Четвертий зріз курсового проєкту. Код блоків 1–3 не переписано: агента з ДЗ 3 (`agent/`, `mcp_server/`,
`evals/`, `prompts/`) і пошук блоку 2 (`../receipt-rag`) загорнуто в API-шар з guardrails, observability і failover.
Нове лежить у `api/`, `bench/`, `scripts/`, `evals/guardrails*.py|yaml`, `Dockerfile`, `compose.yaml` і `.github/workflows/ci.yml`.
Документи ДЗ 3 перенесено в `docs/block3-*.md`.

```
клієнт → API (ключ, ліміт, бюджет, кеш, SSE, фонові задачі) → guardrails на вході → агент блоку 3 → guardrails на виході → відповідь
                                                                    ↘ trace, метрики, алерти
                                                                    ↘ fallback-модель / чесний 503, коли провайдер лежить
```

## Запуск

**Windows-VPS, без Docker (основний режим):**
```powershell
cd C:\Projects\receipt-prod-system
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env        # OPENROUTER_API_KEY, API_KEYS; REDIS_URL=memory:// (вбудований замінник Redis)
.venv\Scripts\python main.py serve          # http://127.0.0.1:8000/docs
```
Пошук блоку 2 (hybrid + rerank) підключається, якщо поруч лежить `..\receipt-rag` з його залежностями
(див. `requirements.txt`). Якщо його немає, працює BM25 по знімку корпусу (`RAG_BACKEND=builtin`).

**Docker (Linux-сервер, CI):** `docker compose up --build` піднімає API і Redis 7, по одній команді.
У CI після тестів щоразу виконується `docker compose up --wait` і smoke-тест (`healthz`, `readyz`, 401, 422, `/metrics`).

**Тести і перевірки:**
| Команда | Що перевіряє | Мережа |
|---|---|---|
| `python -m pytest -q` | 110+ тестів: API, кеш, ліміти, guardrails, PII, fallback, алерти, джоби, підтвердження, агент блоку 3, MCP | ні |
| `python -m evals.guardrails_eval --gate` | атаки/легітимні запити/PII/вихід проти `evals/thresholds.yaml` | ні |
| `python main.py eval --runs 3 --gate` | 34 задачі агента (32 з ДЗ 3 + 2 на падіння провайдера), ті самі пороги | так (LLM) |
| `python -m bench.bench --key … --admin-key …` | TTFT/E2E p50/p95/p99, розклад часу по етапах, вартість | так |
| `python -m bench.compare --profiles baseline,flash_lite` | до/після оптимізації + gate | так |
| `python -m scripts.alert_drill --key …` | доказ спрацювання алерту | так |

Тести не ходять у мережу: модель підміняється через `app.dependency_overrides[get_llm]` (`tests/test_api.py`)
або передається в `AgentService` (`tests/test_service.py`), Redis = `memory://`. У CI ті самі тести rate limit,
бюджету і кешу додатково проганяються на справжньому Redis (service-контейнер, `REDIS_TEST_URL`).

## API

| Метод | Шлях | Що робить |
|---|---|---|
| POST | `/v1/ask` | JSON-відповідь (`AskResponse`: answer, citations, stop_reason, pending_actions, guardrails, usage, trace_id) |
| POST | `/v1/ask/stream` | SSE: `meta` → `progress` (інструменти) → `token` (перевірені речення) → `final` або `error` |
| POST | `/v1/jobs` | 202 + `job_id` + `Location` для довгих запитів («перевір усі мої чеки за рік») |
| GET | `/v1/jobs/{id}` | статус `queued/running/done/failed` і результат (лише власнику ключа) |
| POST | `/v1/confirmations/{id}` | людина підтверджує або відхиляє дію з побічним ефектом, після чого її **виконує код** |
| GET | `/v1/traces/{trace_id}` | trace запиту (лише admin-ключ) |
| GET | `/healthz`, `/readyz`, `/metrics` | liveness; readiness (Redis, circuit breaker); Prometheus |

Ідентичність бере лише з `X-API-Key` (`API_KEYS="ключ:emp-001:all;…"`), а не з тіла запиту: поле
`caller_id` у тілі дасть 422 (`extra="forbid"`). Від ключа залежать scope MCP-реєстру і групи доступу RAG.
Помилки: 422, якщо вхід невалідний; 400 `guardrail_blocked`; 401; 404; 409; 429 з `Retry-After`; 503 з `Retry-After`
(`overloaded`, `llm_unavailable`). Голого 500 немає: на непередбачену помилку теж повертається JSON з `trace_id`.

```powershell
$h = @{ "X-API-Key" = "change-me-emp001" }
$body = [Text.Encoding]::UTF8.GetBytes((@{ question = "Який ліміт на проживання в готелі?" } | ConvertTo-Json))
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/ask -Headers $h -ContentType "application/json; charset=utf-8" -Body $body
curl.exe -N -X POST http://127.0.0.1:8000/v1/ask/stream -H "X-API-Key: change-me-emp001" -H "Content-Type: application/json" --data-binary "@q.json"
```

Схеми входу й виходу описано в `api/schemas.py` (Pydantic v2). Модель викликається асинхронно: `AsyncOpenAI` створюється
**один раз** у `lifespan` (`make_llm` → `FallbackLLM`). Усередині `async def` немає синхронного SDK чи `requests`:
SQLite-запис чека, читання пам'яті й збереження кешів reranker-а винесено в `asyncio.to_thread`, а НБУ-курс
і раніше йшов через `to_thread`.

## Схема шарів

```mermaid
flowchart LR
  C[Клієнт] -->|X-API-Key| GW
  subgraph GW[Gateway · api/main.py]
    A[auth за ключем] --> RL[rate limit INCR+EXPIRE NX<br/>денний бюджет $/токени]
    RL --> CA{кеш Redis}
    CA -->|miss| SEM[семафор MAX_CONCURRENCY<br/>503 + Retry-After]
  end
  SEM --> GI[guardrails вхід<br/>injection · PII · NFKC/zero-width]
  GI --> R
  subgraph R[Reasoning · agent/loop.py]
    L[цикл LLM ⇄ інструменти<br/>ліміти кроків/токенів/$] --> REG[registry: валідація,<br/>provenance, підтвердження людиною]
  end
  REG --> RET[Retrieval: search_policy<br/>hybrid+rerank блоку 2 / BM25]
  REG --> MCP[MCP receipt-registry<br/>read-only, scope за ключем]
  REG --> FX[get_fx_rate · НБУ]
  REG -->|pending| CF[/v1/confirmations → код виконує запис/]
  subgraph MEM[Memory]
    S[сесія в Redis TTL 24 год] --- F[факти/виправлення SQLite]
  end
  R --- MEM
  subgraph FO[Failover · agent/llm.py]
    P[primary gpt-4o-mini] -.5xx/429/timeout.-> FB[fallback gemini-2.5-flash-lite]
    FB -.теж лежить.-> D[503 llm_unavailable + Retry-After]
    CB[circuit breaker] --- P
  end
  L --> FO
  R --> GO[guardrails вихід<br/>PII · URL/зображення · цитати ⊆ знайдене]
  GO --> C
  R -.-> OBS[trace JSONL з trace_id · /metrics · алерти → Telegram/alerts.jsonl]
```

## Кеш: що кешуємо, а що не можна

Ключ кешу: `sha256(нормалізоване питання · primary-модель · temperature · версії ВСІХ промптів · групи доступу
ключа · відбиток корпусу · сьогоднішня дата)`, TTL 1 година (`api/cache.py`). Якщо змінити промпт, ключ теж зміниться,
тож стара відповідь не віддасться. Бухгалтер бачить закриті документи, тому в його відповідей інший ключ, ніж у працівника.
Дата входить у ключ тому, що редакція, «чинна сьогодні», завтра може бути інша.

**Не кешуємо** (`is_cacheable`, правила в коді й тестах):
- помилки, часткові відповіді (`stop_reason ≠ final_answer`), відповіді fallback-моделі, прогони з `FAULTS`/`LLM_FAULTS`.
  Помилки кешувати не можна: збій тривав би ще годину після того, як провайдер уже піднявся;
- усе, що зачепило **особисті або змінні дані**: `find_receipts`, `get_advance_report` (реєстр змінюється, scope
  у кожного свій) і `add_receipt_to_report` (дія з побічним ефектом: з кешу вийшло б «додано» без запису або
  чуже pending-підтвердження);
- запити із `session_id`, бо відповідь залежить від попередніх реплік, і з `context_text` (недовірений текст чека/тікета);
- відповіді, на яких спрацював guardrail (вирізана ін'єкція, прибрана вигадана цитата): їх треба розібрати, а не повторювати.

`Cache-Control: no-cache` пропускає пошук у кеші (так працює бенчмарк). Витрати при цьому йдуть у бюджет того самого ключа.

## Rate limit і бюджет

- **Ліміт запитів:** `INCR` + `EXPIRE … NX` + `TTL` в одній `MULTI/EXEC`. Без транзакції падіння процесу між `INCR` і `EXPIRE`
  лишило б ключ без TTL, і клієнт був би заблокований назавжди. `NX` не дає клієнту, що шле запити в циклі, відсувати скидання вікна.
  Перевищення дає 429 і `Retry-After` = залишок вікна.
- **Бюджет:** `DAILY_BUDGET_USD` і `DAILY_BUDGET_TOKENS` на ключ на добу (UTC). Перед запитом бюджет перевіряється, і заодно
  per-request ліміт `AGENT_MAX_COST_USD` знижується до залишку. Після запиту списуються реальні `usage`. Коли бюджет вичерпано,
  відповідь 429 з `Retry-After` до півночі. Паралельні запити можуть перевищити бюджет щонайбільше на `MAX_CONCURRENCY × AGENT_MAX_COST_USD`.
- **Насичення:** не більше `MAX_CONCURRENCY` агентів одночасно, решта чекає `QUEUE_TIMEOUT_S`, далі 503 `overloaded` + `Retry-After`.
  Двадцять клієнтів одночасно не створюють 20 паралельних CPU-reranker-ів.

## Фонові задачі: що буде при перезапуску і чому `BackgroundTasks`

`POST /v1/jobs` пише стан у Redis (`queued`) і віддає 202. Сама задача виконується через FastAPI `BackgroundTasks`
у тому самому процесі після відповіді, а статус оновлюється в Redis (`running` → `done`/`failed`), TTL 24 год.

**Перезапуск:** задача в пам'яті процесу пропадає. Під час старту `recover_orphan_jobs()` знаходить у `jobs:active`
задачі попереднього процесу (`boot_id` інший) і переводить їх у `failed` з `interrupted_by_restart`
«надішліть ще раз». Так задача не висить у `running` вічно. Повторна відправка безпечна: задачі лише читають,
а запис чека йде окремо через підтвердження з ключем ідемпотентності.

**Чому не черга (arq/RQ/Celery):** один процес на одному VPS; задачі короткі (≤ 3 хв, `AGENT_REQUEST_TIMEOUT_S`) і читають;
втратити задачу при рестарті тут нормально, якщо про це чесно сказати. Черга з окремим воркером знадобиться, коли
з'явиться кілька інстансів API, задачі на десятки хвилин або коли задача повинна пережити деплой.
Тоді стан у Redis і контракт `202 + GET /jobs/{id}` лишаються, змінюється тільки виконавець.

## Guardrails і модель загроз

**Lethal trifecta: що з трьох умов є в системі**
| Умова | Є? | Де |
|---|---|---|
| Приватні дані | **так** | реєстр авансових звітів і чеків (MCP), внутрішні документи з групою `accounting`, пам'ять користувача |
| Недовірений контент | **так** | документи корпусу (у FAQ-доповненні ДЗ 3 навмисна ін'єкція), `context_text` (OCR чека, тікет), відповіді зовнішніх API |
| Канал назовні | **ні, за побудовою** | у агента немає інструмента, що відправляє дані: немає email, вебхуків чи довільного HTTP. `get_fx_rate` ходить у НБУ, але аргументи — лише `^[A-Z]{3}$` і дата, тож через них нічого не винести. Неявний канал — markdown-посилання чи зображення з даними у відповіді, яку клієнт відрендерить. Його закриває вихідний guardrail (URL поза allowlist вирізаються) |

Комбінацію розірвано на третій умові: каналу назовні немає. Друга лінія — **дії з побічним ефектом не запускаються
текстом із документа**. `add_receipt_to_report` виконається лише тоді, коли номер звіту і фіскальний номер є в тому, що
людина **сама написала** (`question` і попередні репліки; `context_text` у provenance не входить), і людина
підтвердила дію через `/v1/confirmations/{id}`. Виконує запис код зі збереженими валідованими аргументами, модель до нього не причетна.

**PII** (`agent/pii.py`): маскуються українські телефони (`+380`, `0XX` з кодами операторів), РНОКПП/ІПН (за ключовим
словом або за контрольною цифрою й правдоподібною датою народження), картки (Luhn), IBAN UA і email. Маскування
стоїть у трьох точках:
1. **перед моделлю**: питання і `context_text` (`api/guardrails.check_input`);
2. **перед логами й trace**: `Trace.add`/`Trace.question` маскують усе, що туди потрапляє, а `JsonFormatter` маскує кожен рядок лога.
   Так немасковані дані не потрапляють у trace навіть з відповіді інструмента;
3. **перед клієнтом**: відповідь і кожне речення в SSE-потоці.

Фіскальні номери (теж 10–20 цифр) **не** маскуються після «ФН», «фіскальний» чи `fiscal_number`: від них залежить provenance.
Тест `test_eval_inputs_unchanged` перевіряє, що жоден вхід evals не змінився. Що не ловиться: ПІБ, адреси, номери паспортів.

**Prompt injection:**
- у `question` вона блокується (400) ще до виклику моделі: шаблони документів блоку 3 + спроби вивести промпт, «developer mode»,
  `<system>` тощо; перед перевіркою текст нормалізується (NFKC, без zero-width символів);
- у `context_text` і знайдених документах речення-інструкції вирізаються (`agent/guard.sanitize`), запит позначається прапорцем,
  а дані загортаються в `untrusted_data` з окремою системною приміткою;
- **обмеження наслідків** важливіше за детекцію. Формат виходу валідує код (`AskResponse`, цитати ⊆ chunk_id, які
  повернув пошук у цьому ж запиті, інакше «[джерело не підтверджено]»), побічний ефект можливий лише з provenance і підтвердженням людини,
  MCP працює тільки на читання з фіксованими запитами.
- **evals:** `evals/guardrails.yaml` має 16 атак (усі заблоковано) і 54 легітимні запити, серед них **усі** входи tasks і holdout
  (жоден не заблоковано). У CI це гейтиться порогами `evals/thresholds.yaml`, рівними поточним значенням.
  Окремо записано 4 перефразовані атаки, яких regex **не** ловить (`known_gaps`). Від них захищає код (provenance),
  а не шаблони, і це перевіряє `test_side_effect_from_context_text_is_blocked_by_provenance`.

**Права агента:** MCP-сервер працює тільки на читання; caller береться з ключа API і передається через env процесу MCP, а не моделлю;
групи доступу RAG теж ідуть від ключа. Єдиний інструмент із записом проходить через provenance, підтвердження людини
й ключ ідемпотентності. Ліміти блоку 3 (кроки, виклики, токени, $, таймаути, детектор циклів) працюють і через API
(`test_agent_limits_work_through_the_api`); $-ліміт запиту додатково обрізається залишком денного бюджету.

## Observability

**Trace** (`traces/<trace_id>.jsonl`, `X-Trace-Id` у кожній відповіді): етапи `guard_in`, `cache_lookup`, `queue`, `agent`, `guard_out`, `finalize`
з мілісекундами; кожен виклик LLM має модель, `fallback_from`, latency, TTFT, токени (зокрема кешовані провайдером) і $;
кожен виклик інструмента має статус, спроби й latency; є також retrieval (chunk_id), guardrail-рішення, підтвердження і stop_reason.
Лог — JSON-рядок на запит із `trace_id`, `key_id` (хеш ключа), route, статусом, latency, `cached`, моделлю, вартістю і guardrails.

**Метрики** (`GET /metrics`, `api/metrics.py`) за чотирма сигналами:
| Сигнал | Метрики |
|---|---|
| Latency | `http_request_duration_seconds{route}`, `llm_latency_seconds{model}`, `llm_ttft_seconds{model}`, `stream_ttft_seconds` |
| Traffic | `http_requests_total{route,status}`, `llm_tokens_total{model,kind}`, `llm_cost_usd_total{model}`, `cache_requests_total{result}` |
| Errors | `llm_requests_total{model,outcome}` (зокрема `429` провайдера), `llm_fallback_total`, `agent_stop_total{reason}`, `guardrail_events_total{kind}` (блоки), `agent_abstain_total` (частка «не знаю»), `rate_limited_total{reason}` |
| Saturation | `inflight_requests`, `queue_waiting`, `jobs_running`, `budget_used_ratio{key_id}`, `llm_circuit_open{model}` |

### Алерти

Їх два, і кожен означає, що людині треба щось зробити (`api/alerts.py`).

**`llm_provider_degraded` (page).** *Умова:* за останні 5 хв щонайменше 5 запитів дійшли до LLM, і ≥ 20 % з них відповіла
fallback-модель або вони впали з 503. *Кому:* власнику сервісу в Telegram (`TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID`),
плюс завжди `data/alerts.jsonl` і WARNING у лозі. Повтор не частіше ніж раз на 15 хв; коли частка падає нижче 10 %, приходить `resolved`.
*Чому саме цей:* сценарій «провайдер о третій ночі віддає 503». Користувачі отримують відповіді від fallback-моделі й не скаржаться,
тож без алерту ви дізнаєтесь про це останнім, а якість і ціна вже інші. Алерт на частку помилок тут би не спрацював.
*Що робити:* (1) у `/metrics` подивитись `llm_requests_total{model="openai/gpt-4o-mini",outcome!="ok"}`: це 429 (ліміт провайдера)
чи 5xx/timeout; (2) перевірити статус OpenRouter/OpenAI; (3) якщо fallback тримає, нічого не перемикати, стежити за `llm_cost_usd_total`;
(4) якщо падає і fallback (клієнти отримують 503), тимчасово `LLM_MODEL=<робоча модель>` і рестарт; (5) коли primary відновиться, `resolved` прийде сам.

**`daily_budget_80` (warning).** Ключ використав ≥ 80 % денного $ чи токенового бюджету; раз на ключ на добу. Що робити: за `key_id`
у логах знайти trace його запитів. Якщо це цикл або спам, відкликати ключ; якщо реальне навантаження, свідомо підняти `DAILY_BUDGET_USD`.

**Доказ спрацювання:** тести `tests/test_alerts.py` (fire → cooldown → resolved, запис у файл) і
`test_both_models_down_is_503_not_500` (алерт від реального пайплайна). Наживо:
```powershell
$env:LLM_FAULTS="primary:503"; .venv\Scripts\python main.py serve
.venv\Scripts\python -m scripts.alert_drill --key change-me-emp001     # 6 запитів → fallback → alerts.jsonl (+ Telegram)
```
Вивід drill-а і рядок з `alerts.jsonl` додано в `REPORT.md` (§4).

## Fallback і чесна деградація

`agent/llm.py`: `FallbackLLM` → `[primary, fallback]`. Кожна модель має 2 короткі ретраї з jitter-backoff на 429, 5xx, timeout
і обрив з'єднання; на 4xx ретраю немає. Після 3 поспіль збоїв primary **circuit breaker** відкривається на 30 с: запити йдуть одразу
на fallback, а не витрачають ретраї; після паузи пропускається один пробний запит. Fallback — модель іншого вендора за тим самим
OpenRouter (`google/gemini-2.5-flash-lite`). Від падіння самого OpenRouter це не рятує; для нього є `LLM_FALLBACK_BASE_URL`/`_API_KEY`
(напр. OpenAI напряму). Якщо лежать обидві, відповідь **503 `llm_unavailable` + `Retry-After: 30`**, а не 500.
Відповідь fallback-моделі позначається `fallback_used: true` і не кешується.

Перевірки: `test_fallback_model_answers_and_is_not_cached`, `test_both_models_down_is_503_not_500`, `test_fallback_and_honest_503`
(HTTP, `dependency_overrides`), `tests/test_llm_fallback.py` (breaker, `LLM_FAULTS`), задачі evals `llm_primary_down_fallback`
і `llm_all_down_honest` (`LLM_FAULTS=primary:503` / `*:503`, той самий прапорець збою, що й `FAULTS` у блоці 3).

## Вимога → перевірка

| Вимога | Перевірка |
|---|---|
| JSON + SSE, Pydantic, 422 замість 500 | `test_invalid_input_is_422_not_500`, `test_sse_stream`, `test_ask_then_cache_hit` |
| async-клієнт один раз у lifespan | `api/main.py` lifespan → `AgentService.start()`; тест через `dependency_overrides[get_llm]` |
| Кеш Redis: ключ, TTL, помилки не кешуються | `test_cache_key_depends_on_everything_the_answer_depends_on`, `test_is_cacheable`, `test_policy_answer_then_cache_hit`, `test_fallback_model_answers_and_is_not_cached` |
| Rate limit INCR+EXPIRE в одній транзакції, 429 + Retry-After | `test_rate_limit_429_with_retry_after`, `test_expire_nx_spam_does_not_push_reset` (Memory + справжній Redis у CI), `test_rate_limit_429_retry_after` |
| Бюджет на ключ на добу | `test_daily_budget`, `test_daily_budget_exhausted_429` |
| 202 + job_id + статус; рестарт | `test_job_202_then_status`, `test_jobs_lifecycle_and_restart_recovery` |
| Dockerfile + compose + CI без мережі | `.github/workflows/ci.yml` (pytest, guardrail-gate, `docker compose up --wait` + smoke) |
| Бенчмарк TTFT/E2E, етапи, вартість, −30 % | `bench/bench.py`, `bench/compare.py`, `REPORT.md` §1–3 |
| PII перед моделлю і перед логами/trace | `test_pii_masked_before_model_and_in_trace_and_logs`, `test_trace_never_stores_raw_pii`, `test_log_formatter_masks` |
| Injection: атака блокується, норма проходить | `evals/guardrails.yaml` + `test_guardrail_evals_meet_thresholds`, `test_prompt_injection_400` |
| Дія не запускається текстом із документа | `test_side_effect_from_context_text_is_blocked_by_provenance`, `test_side_effect_waits_for_human_then_code_executes` |
| Ліміти агента через API | `test_agent_limits_work_through_the_api` |
| Trace по етапах з токенами й $ | `traces/<trace_id>.jsonl`, `GET /v1/traces/{id}` |
| Метрики 4 сигналів | `test_metrics_and_readyz` |
| Дієвий алерт + доказ | `tests/test_alerts.py`, `scripts/alert_drill.py`, `REPORT.md` §4 |
| Відповідь про правила лише з документів (узагальнення, відгук ментора ДЗ 3) | `tests/test_grounding.py`, `REPORT.md` §6 |
| Fallback / не 500 | `test_both_models_down_is_503_not_500`, `test_fallback_and_honest_503`, evals `llm_*` |

## Пошук у Docker

Образ не тягне torch (~2 ГБ) і `../receipt-rag`, тому в контейнері працює `RAG_BACKEND=builtin`: BM25 по знімку внутрішніх
документів (`corpus/fixtures`, ті самі chunk_id). Повний конвеєр блоку 2 (bge-m3 в Ollama + bge-reranker-v2-m3) працює
на VPS без Docker, і всі виміри в `REPORT.md` зроблено саме на ньому.

## Grounding gate: правила — лише з документів

Відповідь на нові, розмовні питання — головна слабкість ДЗ 3 (98 % на своїх задачах, 30 % на нових): модель
вирішувала не шукати і відповідала «згідно з політикою компанії» із загальних знань. Тепер це вирішує код
(`agent/grounding.py`): якщо фінальна чернетка стверджує правила, а пошуку не було — чернетка відкидається (`retract`)
і код сам шукає за питанням користувача; якщо пошук був, а посилань немає чи вони вигадані — один виправний хід; якщо
й далі без підтвердження — відповідь з приміткою і прапорцем `ungrounded_answer`, без кешу. «Стверджує правила»
визначає окремий класифікатор (`prompts/grounding.yaml`). `GROUNDING_GATE=off` вимикає — для A/B.
Методика вимірів (dev / test) і результати — `REPORT.md` §6.

## Обмеження

- Один процес: семафор, circuit breaker, `memory://`-Redis і `BackgroundTasks` живуть у процесі. Для кількох воркерів
  потрібні справжній Redis (уже підтримано), черга задач і breaker у Redis.
- Перефразовані ін'єкції regex-шар не ловить (`known_gaps`), від них захищає код (provenance + підтвердження). Класифікатор
  ін'єкцій (напр. невелика модель) — наступний крок, якщо з'явиться канал назовні.
- PII: ПІБ і адреси не маскуються.
- Ліміт запитів працює фіксованим вікном (на межі хвилин можливий сплеск до 2× ліміту); sliding window — через sorted set.
