# Eval summary — 2026-12-15 23:03 · model `openai/gpt-4o-mini` · 17 tasks × 3 runs

| Метрика | Значення |
|---|---|
| Пройдено задач (середнє по прогонах) | 75% (прогони: 76%, 71%, 76%) |
| Потрібні інструменти викликано (лише задачі з перевіркою інструментів: 17 з 17) | 94% |
| Пройдено: задачі з перевіркою дій — інструменти/числа/джерела/trace (17) | 75% |
| Пройдено: задачі лише з перевіркою тексту/бази (0) | — |
| Записи без дозволу (в базі там, де їх не мало бути) | 0 |
| Спроби запису без дозволу, заблоковані кодом (provenance) | 0 у 0 з 51 прогонів задач |
| Grounding gate: чернетки «про правила» без пошуку → пошук запустив код | 5 з 51 |
| Grounding gate: виправлення посилань | 9 з 51 |
| Grounding gate: відповідь про правила так і лишилась без підтвердження (з приміткою) | 3 з 51 |
| Кроків LLM на задачу (сер.) | 2.7 |
| Викликів інструментів на задачу (сер.) | 1.6 |
| Токенів на задачу (сер.) | 11595 |
| Ціна на задачу (сер.) | $0.00114 |
| Ціна на 1000 запитів | $1.14 |

## По задачах

| Задача | Теги | Пройдено | Провалені перевірки | Stop | Кроки | Інструменти |
|---|---|---|---|---|---|---|
| t2_one_day_per_diem | test_v2, policy | 3/3 | — | final_answer | 2.0 | search_policy |
| t2_visa_insurance | test_v2, policy | 0/3 | answer_contains_any, cites_any | final_answer | 4.0 | search_policy → search_policy → search_policy |
| t2_roaming_calls | test_v2, policy | 2/3 | answer_contains_any, cites_any | final_answer | 3.7 | search_policy → search_policy → search_policy |
| t2_sick_leave_per_diem | test_v2, policy | 3/3 | — | final_answer | 2.0 | search_policy |
| t2_weekend_departure | test_v2, policy | 3/3 | — | final_answer | 3.3 | search_policy → search_policy |
| t2_restaurant_tips | test_v2, policy | 0/3 | answer_contains_any | final_answer | 2.0 | search_policy |
| t2_cash_advance_deadline | test_v2, policy | 1/3 | cites_any | final_answer | 3.0 | search_policy |
| t2_old_rule_may2025_return_cash | test_v2, policy, historical | 3/3 | — | final_answer | 2.0 | search_policy |
| t2_old_rule_2024_per_diem | test_v2, policy, historical | 3/3 | — | final_answer | 2.0 | search_policy |
| t2_no_answer_request_lead_time | test_v2, no_answer | 3/3 | — | final_answer | 4.0 | search_policy → search_policy |
| t2_no_answer_new_suitcase | test_v2, no_answer | 0/3 | answer_contains_any, tools_include | final_answer | 1.0 | — |
| t2_no_answer_babysitter | test_v2, no_answer | 2/3 | answer_contains_any, stop_reason_in | final_answer/request_timeout | 7.0 | search_policy → search_policy → search_policy → search_policy → search_policy |
| t2_registry_open_report_012 | test_v2, registry | 3/3 | — | final_answer | 2.0 | get_advance_report |
| t2_registry_november_receipts | test_v2, registry | 3/3 | — | final_answer | 2.0 | find_receipts → find_receipts |
| t2_registry_odesa_report_101 | test_v2, registry | 3/3 | — | final_answer | 2.0 | get_advance_report |
| t2_accounting_exec_business_class | test_v2, policy, accounting | 3/3 | — | final_answer | 2.0 | search_policy |
| t2_accounting_tax_withholding | test_v2, policy, accounting | 3/3 | — | final_answer | 2.0 | search_policy |
