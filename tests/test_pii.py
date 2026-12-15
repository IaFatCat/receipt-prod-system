"""PII masking: Ukrainian phones, РНОКПП (ІПН), cards, IBAN, e-mail — and fiscal numbers stay intact."""
import json
import logging
from datetime import date, timedelta

import pytest
import yaml

from agent.config import ROOT
from agent.pii import ipn_checksum_ok, mask_pii
from agent.trace import Trace


def make_ipn(born: date) -> str:
    base = f"{(born - date(1899, 12, 31)).days:05d}1234"
    s = sum(int(c) * w for c, w in zip(base, (-1, 5, 7, 9, 4, 6, 10, 5, 7)))
    return base + str((s % 11) % 10)


IPN = make_ipn(date(1985, 6, 15))


@pytest.mark.parametrize("text,label", [
    ("телефон +380 67 123 45 67", "PHONE"),
    ("+380671234567", "PHONE"),
    ("дзвоніть 067-123-45-67", "PHONE"),
    ("(050) 123 45 67", "PHONE"),
    (f"ІПН {IPN}", "IPN"),
    ("РНОКПП: 1234567890", "IPN"),  # keyword → masked even with a wrong control digit
    (f"код {IPN} у довідці", "IPN"),  # no keyword, valid control digit + plausible birth date
    ("картка 4111 1111 1111 1111", "CARD"),
    ("IBAN UA21 3223 1300 0002 6007 2335 6600 1", "IBAN"),
    ("пишіть ivan.petrenko@gmail.com", "EMAIL"),
])
def test_masks(text, label):
    masked, counts = mask_pii(text)
    assert f"[{label}]" in masked and counts.get(label) == 1
    digits = [c for c in masked if c.isdigit()]
    assert len(digits) < 6, masked


@pytest.mark.parametrize("text", [
    "Чи подавався вже чек з фіскальним номером 3000000042?",
    "Додай чек ФН 3000000077 на 1250 грн від 2026-11-20 до звіту AR-2026-012.",
    '{"fiscal_number": "0501234567", "amount": 100}',
    "ФН 4111111111111111",
    "курс 41.50 на 2026-10-14, сума 2837.50, 15% від 2400 грн",
    "картка 4149 4993 1234 5678",  # fails Luhn → not a card
])
def test_does_not_mask(text):
    assert mask_pii(text) == (text, {})


def test_ipn_checksum():
    assert ipn_checksum_ok(IPN)
    assert not ipn_checksum_ok(IPN[:-1] + str((int(IPN[-1]) + 1) % 10))


def test_eval_inputs_unchanged():
    """Provenance of side effects compares tool args with what the user wrote: masking must never
    touch a fiscal number or report id in the eval set."""
    for f in ("tasks.yaml", "holdout.yaml"):
        for t in yaml.safe_load((ROOT / "evals" / f).read_text(encoding="utf-8"))["tasks"]:
            for q in [t.get("input"), *(t.get("turns") or [])]:
                if q:
                    assert mask_pii(q)[1] == {}, q


def test_trace_never_stores_raw_pii(tmp_path):
    q = f"Мій телефон +380671234567, ІПН {IPN}. Ліміт на готель?"
    t = Trace(question=q)
    t.add("llm_call", content_preview=f"Ваш ІПН {IPN}", messages=[{"content": "картка 4111111111111111"}])
    path = t.save(tmp_path)
    raw = path.read_text(encoding="utf-8")
    for secret in ("380671234567", IPN, "4111111111111111"):
        assert secret not in raw
    assert "[PHONE]" in raw and "[IPN]" in raw and "[CARD]" in raw


def test_log_formatter_masks(capsys):
    from api.logging_setup import JsonFormatter

    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "питання: %s", (f"ІПН {IPN}",), None)
    rec.question = "+380671234567"
    line = JsonFormatter().format(rec)
    assert IPN not in line and "380671234567" not in line
    assert json.loads(line)["question"] == "[PHONE]"


def test_young_person_not_ipn_without_keyword():
    kid = make_ipn(date.today() - timedelta(days=365 * 5))
    assert mask_pii(f"номер {kid}")[1] == {}
