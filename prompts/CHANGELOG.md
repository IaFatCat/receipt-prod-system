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
