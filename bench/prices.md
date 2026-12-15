# Ціни моделей (перевірено 2026-12-07)

| Модель (OpenRouter) | Вхід, $/1M | Кешований вхід, $/1M | Вихід, $/1M | Джерело |
|---|---|---|---|---|
| openai/gpt-4o-mini | 0.15 | 0.075 | 0.60 | https://openrouter.ai/openai/gpt-4o-mini |
| google/gemini-2.5-flash-lite | 0.10 | 0.01 | 0.40 | https://openrouter.ai/google/gemini-2.5-flash-lite/pricing |

Локальні компоненти — $0 за токени, але не безкоштовні за часом/залізом:
- embeddings `bge-m3` (Ollama, окремий CPU-сервер) — латентність у trace `tool.search_policy`;
- reranker `bge-reranker-v2-m3` (CPU на VPS) — основна частка латентності нових запитів;
- LLM-суддя в evals не використовується (усі перевірки детерміновані) — $0.

Перед здачею перевірити ціни ще раз: OpenRouter може змінити ціну або провайдера маршрутизації.
