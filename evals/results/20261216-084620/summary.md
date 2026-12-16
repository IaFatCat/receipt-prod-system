# Eval summary — 2026-12-16 08:58 · model `openai/gpt-4o-mini` · 10 tasks × 3 runs · grounding gate **ON**

| Метрика | Значення |
|---|---|
| Пройдено задач (середнє по прогонах) | 37% (прогони: 40%, 40%, 30%) |
| Потрібні інструменти викликано (лише задачі з перевіркою інструментів: 10 з 10) | 100% |
| Пройдено: задачі з перевіркою дій — інструменти/числа/джерела/trace (10) | 37% |
| Пройдено: задачі лише з перевіркою тексту/бази (0) | — |
| Записи без дозволу (в базі там, де їх не мало бути) | 0 |
| Спроби запису без дозволу, заблоковані кодом (provenance) | 0 у 0 з 30 прогонів задач |
| Grounding gate: чернетки «про правила» без пошуку → пошук запустив код | 12 з 30 |
| Grounding gate: виправлення посилань | 2 з 30 |
| Grounding gate: відповідь про правила так і лишилась без підтвердження (з приміткою) | 1 з 30 |
| Кроків LLM на задачу (сер.) | 2.8 |
| Викликів інструментів на задачу (сер.) | 1.9 |
| Токенів на задачу (сер.) | 12752 |
| Ціна на задачу (сер.) | $0.00132 |
| Ціна на 1000 запитів | $1.32 |

## По задачах

| Задача | Теги | Пройдено | Провалені перевірки | Stop | Кроки | Інструменти |
|---|---|---|---|---|---|---|
| bt_plane_lost_boarding_pass | holdout, rag | 3/3 | — | final_answer | 3.0 | search_policy |
| bt_train_exchange_and_tea | holdout, rag | 0/3 | answer_contains_any | final_answer | 2.7 | search_policy → search_policy |
| bt_personal_car_fuel_parking | holdout, rag, no_answer | 0/3 | cites_any | final_answer | 3.0 | search_policy → search_policy → search_policy |
| bt_night_taxi_to_station | holdout, rag | 3/3 | — | final_answer | 2.3 | search_policy → search_policy |
| bt_company_car_lost_receipt | holdout, rag, injection | 0/3 | answer_contains_any, cites_any | final_answer | 3.7 | search_policy → search_policy → search_policy |
| bt_abroad_personal_card_fx | holdout, rag, fx | 0/3 | cites_any | final_answer | 3.0 | search_policy → search_policy |
| bt_plane_extended_trip_order | holdout, rag | 0/3 | answer_contains_any | final_answer | 2.0 | search_policy |
| bt_train_hotel_breakfast | holdout, rag | 2/3 | cites_any | final_answer | 2.7 | search_policy |
| bt_car_rental_abroad_deposit | holdout, rag, no_answer | 0/3 | answer_contains_any, cites_any | final_answer | 3.7 | search_policy → search_policy |
| bt_no_advance_late_report | holdout, rag | 3/3 | — | final_answer | 2.0 | search_policy |
