# Prompts changelog

Версії системного промпту й описів інструментів. Кожна зміна — новий `version` у YAML
і рядок тут з причиною (зазвичай — провал конкретної eval-задачі).

| Дата | Файл | Версія | Що змінено | Чому |
|---|---|---|---|---|
| 2026-11-29 | system.yaml | 1.0.0 | Перша версія | — |
| 2026-11-29 | tools/*.yaml | 1.0.0 | Перші описи 5 інструментів | — |
| 2026-11-29 | system.yaml | 1.1.0 | Посилання [chunk_id], `as_of` = дата чека, `conflicts.applies`, `get_advance_report` | Перехід на корпус і пошук блоку 2 (receipt-rag) |
| 2026-11-29 | tools/search_policy.yaml | 1.1.0 | Опис корпусу receipt-rag, аргумент `as_of` | те саме |
| 2026-11-29 | tools/get_advance_report.yaml | 1.0.0 | Новий MCP-інструмент замість `get_expense_limits` | Ліміти є в Положенні (корпус), дублювати їх у реєстрі = два джерела правди |
| 2026-11-29 | system.yaml | 1.2.0 | Завжди шукати; повторний пошук на порожньому; обов'язкове речення про редакції; `find_receipts` для списку; додавати в тому ж запиті й передавати статус | Прогін 1: policy_receipt_check, policy_minibar, policy_hotel_limit_conflict, budget_check_all_year, add_receipt_repeat_request |
| 2026-11-29 | tools/search_policy.yaml | 1.2.0 | `top_k ≥ 3`, `hint` на порожньому, `conflicts.note` | Прогін 1: policy_minibar (модель дала top_k=1 → abstain), policy_hotel_limit_conflict |
| 2026-11-29 | tools/find_receipts.yaml | 1.1.0 | Явний приклад «усі мої чеки за рік» | Прогін 1: budget_check_all_year (агент попросив номери чеків у користувача) |
| 2026-11-29 | system.yaml | 1.3.0 | Порожній `find_receipts` = ще не подавався; номер звіту лише від користувача; посилання на кожну суму | Прогін 2: регресія від 1.2.0 (add_receipt_confirmed, add_receipt_drop_idempotent, add_receipt_repeat_request), add_receipt_missing_report, restricted_doc_accountant |
| 2026-11-29 | tools/find_receipts.yaml | 1.2.0 | Семантика порожнього результату | те саме |
| 2026-12-07 | grounding.yaml | 1.0.0 | Новий класифікатор для grounding gate: чи стверджує чернетка щось про правила | Відгук ментора ДЗ 3: holdout 30% проти 98% на своїх задачах; у 10/30 відповідей «з політики компанії» без пошуку |
| 2026-12-15 | grounding.yaml | 1.1.0 | Друге поле `question_about_rules`: чи ПИТАЄ користувач про правило. Якщо так, а пошуку не було — код шукає, навіть коли чернетка лише просить реквізити | test_v2 `t2_no_answer_new_suitcase` 0/3: агент просив номер звіту замість відповіді про правило; dev-задача `dev_rule_question_not_deflected` |
| 2026-12-15 | agent/grounding.py (FORCE_SEARCH_NOTE, FORCE_SEARCH_QUESTION_NOTE) | — | Після примусового пошуку факти з інших інструментів (реєстр, курс НБУ) лишаються чинними; якщо норми не знайдено — ще один пошук коротшим формулюванням правила | Регресія на dev: receipt_outside_trip 0/3, fx_conversion 1/3 — після примусового пошуку модель відкидала дати звіту / курс і відповідала «в документах немає» |
| 2026-12-16 | agent/grounding.py (DRAFT_WITH_FACTS_NOTE) | — | Якщо відкинута чернетка спиралась на інші інструменти (реєстр, НБУ), вона повертається моделі як факти: правило з документів додається, а не заміняє відповідь. Чернетка «з політики» без інших інструментів — як і раніше, не повертається | Гейт 2026-12-16: receipt_outside_trip 0/3, fx_conversion 1/3 і після попередньої правки вказівки |
