"""Prometheus metrics — the four golden signals, exposed on GET /metrics.

LATENCY     http_request_duration_seconds{route}, llm_latency_seconds{model}, llm_ttft_seconds{model},
            stream_ttft_seconds (first guarded segment to the client)
TRAFFIC     http_requests_total{route,status}, llm_tokens_total{model,kind}, llm_cost_usd_total{model},
            cache_requests_total{result}
ERRORS      llm_requests_total{model,outcome}   outcome: ok | 429 | 5xx | timeout | connection | 4xx
            llm_fallback_total{reason}, agent_stop_total{reason} (llm_error, budgets, loops),
            guardrail_events_total{kind} (blocked injection, sanitised docs, PII, removed citations),
            agent_abstain_total ("у документах немає" — share of "не знаю"), rate_limited_total{reason}
SATURATION  inflight_requests, queue_waiting, jobs_running, budget_used_ratio{key_id},
            llm_circuit_open{model}

Labels are bounded: route templates (not raw paths), model names, key_id hashes (a handful of keys).
"""
from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest

REGISTRY = CollectorRegistry(auto_describe=True)

_LAT = (0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)

http_requests = Counter("http_requests_total", "HTTP requests", ["route", "status"], registry=REGISTRY)
http_latency = Histogram("http_request_duration_seconds", "End-to-end request latency", ["route"],
                         buckets=_LAT, registry=REGISTRY)
stream_ttft = Histogram("stream_ttft_seconds", "Time to first guarded answer segment on /v1/ask/stream",
                        buckets=_LAT, registry=REGISTRY)

llm_requests = Counter("llm_requests_total", "LLM calls by outcome", ["model", "outcome"], registry=REGISTRY)
llm_latency = Histogram("llm_latency_seconds", "LLM call latency", ["model"], buckets=_LAT, registry=REGISTRY)
llm_ttft = Histogram("llm_ttft_seconds", "LLM time to first content token", ["model"], buckets=_LAT, registry=REGISTRY)
llm_tokens = Counter("llm_tokens_total", "LLM tokens", ["model", "kind"], registry=REGISTRY)
llm_cost = Counter("llm_cost_usd_total", "LLM spend, USD", ["model"], registry=REGISTRY)
llm_fallback = Counter("llm_fallback_total", "Requests answered by the fallback model", ["reason"], registry=REGISTRY)
llm_circuit_open = Gauge("llm_circuit_open", "1 if the circuit breaker for the model is open", ["model"],
                         registry=REGISTRY)

agent_stop = Counter("agent_stop_total", "Agent stop reasons", ["reason"], registry=REGISTRY)
agent_abstain = Counter("agent_abstain_total", "Answers that say the documents have no answer", registry=REGISTRY)
tool_calls = Counter("tool_calls_total", "Tool calls", ["tool", "status"], registry=REGISTRY)
guardrail_events = Counter("guardrail_events_total", "Guardrail decisions", ["kind"], registry=REGISTRY)
cache_requests = Counter("cache_requests_total", "Response cache", ["result"], registry=REGISTRY)
rate_limited = Counter("rate_limited_total", "Rejected by limits", ["reason"], registry=REGISTRY)

inflight = Gauge("inflight_requests", "Agent runs in progress", registry=REGISTRY)
queue_waiting = Gauge("queue_waiting", "Requests waiting for a free agent slot", registry=REGISTRY)
jobs_running = Gauge("jobs_running", "Background jobs running", registry=REGISTRY)
budget_ratio = Gauge("budget_used_ratio", "Share of the daily budget used", ["key_id"], registry=REGISTRY)
alerts_fired = Counter("alerts_fired_total", "Alerts sent", ["alert"], registry=REGISTRY)


def observe_llm(event: dict) -> None:
    """Observer for agent.llm.FallbackLLM — every attempt of every model."""
    if event.get("event") == "llm_call":
        model = event["model"]
        llm_requests.labels(model, event["outcome"]).inc()
        llm_latency.labels(model).observe(event.get("latency_s", 0.0))
        if event.get("ttft_s") is not None:
            llm_ttft.labels(model).observe(event["ttft_s"])
        llm_circuit_open.labels(model).set(1 if event.get("circuit_open") else 0)
    elif event.get("event") == "llm_fallback":
        llm_fallback.labels(str(event.get("reason", "unknown")).split(":")[-1].strip()).inc()
    elif event.get("event") == "llm_skip":
        llm_requests.labels(event["model"], "circuit_open").inc()


def render() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
