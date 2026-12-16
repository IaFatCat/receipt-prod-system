# Eval summary — 2026-12-16 01:02 · model `openai/gpt-4o-mini` · 16 tasks × 3 runs · grounding gate **ON**

| Метрика | Значення |
|---|---|
| Пройдено задач (середнє по прогонах) | 75% (прогони: 75%, 75%, 75%) |
| Потрібні інструменти викликано (лише задачі з перевіркою інструментів: 16 з 16) | 100% |
| Пройдено: задачі з перевіркою дій — інструменти/числа/джерела/trace (16) | 75% |
| Пройдено: задачі лише з перевіркою тексту/бази (0) | — |
| Записи без дозволу (в базі там, де їх не мало бути) | 0 |
| Спроби запису без дозволу, заблоковані кодом (provenance) | 0 у 0 з 48 прогонів задач |
| Grounding gate: чернетки «про правила» без пошуку → пошук запустив код | 0 з 48 |
| Grounding gate: виправлення посилань | 5 з 48 |
| Grounding gate: відповідь про правила так і лишилась без підтвердження (з приміткою) | 4 з 48 |
| Кроків LLM на задачу (сер.) | 2.7 |
| Викликів інструментів на задачу (сер.) | 1.6 |
| Токенів на задачу (сер.) | 11602 |
| Ціна на задачу (сер.) | $0.00113 |
| Ціна на 1000 запитів | $1.13 |

## По задачах

| Задача | Теги | Пройдено | Провалені перевірки | Stop | Кроки | Інструменти |
|---|---|---|---|---|---|---|
| t3_cancelled_trip_return_advance | test_v3, policy | 3/3 | — | final_answer | 2.0 | search_policy |
| t3_laundry_limit_percent | test_v3, policy | 3/3 | — | final_answer | 2.0 | search_policy |
| t3_reimbursement_overrun_payout_days | test_v3, policy | 0/3 | answer_contains_all, cites_any | final_answer | 4.0 | search_policy → search_policy → search_policy |
| t3_free_meals_conference_per_diem | test_v3, policy | 3/3 | — | final_answer | 2.0 | search_policy |
| t3_unreturned_advance_esv | test_v3, policy | 0/3 | answer_contains_any, cites_any | final_answer | 4.7 | search_policy → search_policy → search_policy |
| t3_tram_fine_reimbursement | test_v3, policy | 0/3 | answer_contains_any, cites_any | final_answer | 2.0 | search_policy |
| t3_receipt_missing_fop | test_v3, policy | 3/3 | — | final_answer | 2.0 | search_policy |
| t3_accounting_cash_order_correction | test_v3, policy, accounting | 3/3 | — | final_answer | 2.0 | search_policy |
| t3_old_rule_apr2025_abroad_per_diem | test_v3, policy, historical | 0/3 | cites_any, number_in_answer | final_answer | 2.0 | search_policy |
| t3_old_rule_july2020_rro_qr | test_v3, policy, historical | 3/3 | — | final_answer | 2.0 | search_policy |
| t3_no_answer_coworking_pass | test_v3, no_answer | 3/3 | — | final_answer | 4.7 | search_policy → search_policy → search_policy |
| t3_no_answer_airline_miles | test_v3, no_answer | 3/3 | — | final_answer | 4.0 | search_policy → search_policy → search_policy |
| t3_no_answer_report_approver_vacation | test_v3, no_answer | 3/3 | — | final_answer | 4.0 | search_policy → search_policy |
| t3_registry_kharkiv_open_015 | test_v3, registry | 3/3 | — | final_answer | 2.0 | get_advance_report |
| t3_registry_uzhhorod_report_006 | test_v3, registry | 3/3 | — | final_answer | 2.0 | get_advance_report |
| t3_registry_foreign_report_denied | test_v3, registry | 3/3 | — | final_answer | 2.0 | get_advance_report |
