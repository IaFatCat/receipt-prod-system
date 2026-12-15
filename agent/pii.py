"""PII masking for Ukrainian data. One function, used at three choke points:

  1. before the model   — user question / untrusted context (api.guardrails.check_input)
  2. before trace/logs  — Trace.add / Trace.question, logging filter (api.observability)
  3. before the client  — final answer and streamed segments (api.guardrails.check_output)

Rules (order matters: longer/more specific first):
  IBAN     UA + 27 digits (spaces allowed)
  CARD     13–19 digits (groups of 4 allowed) that pass Luhn
  PHONE    +380 / 380 / 0 + Ukrainian operator code, any separators
  IPN      РНОКПП (ІПН): 10 digits. Masked when a keyword is near (ІПН, РНОКПП, ідентифікаційний/податковий
           номер), or — without a keyword — when the control digit is valid AND the encoded birth date is
           plausible. Never masked right after a fiscal-number context (ФН, фіскальний, fiscal_number, чек №):
           fiscal numbers are 10–20 digits too and the agent needs them (provenance of side effects).
  EMAIL    standard address

Known gaps (documented in README): personal names, addresses, passport/ID-card numbers are not detected.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

PLACEHOLDERS = ("[IBAN]", "[CARD]", "[PHONE]", "[IPN]", "[EMAIL]")

_FISCAL_CTX = re.compile(r"(фіскальн\w*|\bФН\b|fiscal\w*|\bчек\w*\s*(№|#|номер)|\bПРРО\b)[^\d]{0,30}$", re.I)
_IPN_CTX = re.compile(r"(ІПН|ИНН|РНОКПП|ідентифікаційн\w*\s+(код|номер)|податков\w*\s+номер|\bIPN\b|\btax\s*id)"
                      r"[^\d]{0,25}$", re.I)

_IBAN = re.compile(r"\bUA\d{2}(?:\s?\d){25}\b", re.I)
_CARD = re.compile(r"(?<![\d\-])(?:\d[ \-]?){12,18}\d(?![\d\-])")
_OPS = "39|50|63|66|67|68|73|89|91|92|93|94|95|96|97|98|99"
_PHONE = re.compile(
    rf"(?<![\d\w])(?:\+?\s?38[\s\-]?)?\(?0(?:{_OPS})\)?[\s\-]?\d{{3}}[\s\-]?\d{{2}}[\s\-]?\d{{2}}(?!\d)"
)
_PHONE_INTL = re.compile(rf"\+\s?380[\s\-]?\(?(?:{_OPS})\)?[\s\-]?\d{{3}}[\s\-]?\d{{2}}[\s\-]?\d{{2}}(?!\d)")
_TEN = re.compile(r"(?<![\d\w])\d{10}(?![\d\w])")
_EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")

_IPN_W = (-1, 5, 7, 9, 4, 6, 10, 5, 7)


def ipn_checksum_ok(d: str) -> bool:
    s = sum(int(c) * w for c, w in zip(d[:9], _IPN_W))
    return (s % 11) % 10 == int(d[9])


def ipn_birthdate_plausible(d: str, today: date | None = None) -> bool:
    born = date(1899, 12, 31) + timedelta(days=int(d[:5]))
    today = today or date.today()
    return date(1920, 1, 1) <= born <= today - timedelta(days=14 * 365)


def luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for c in reversed(digits):
        n = int(c)
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def _fiscal_before(text: str, start: int) -> bool:
    return bool(_FISCAL_CTX.search(text[max(0, start - 45):start]))


def mask_pii(text: str) -> tuple[str, dict[str, int]]:
    """Return (masked_text, {kind: count})."""
    if not text:
        return text, {}
    counts: dict[str, int] = {}

    def sub(rx: re.Pattern[str], label: str, s: str, keep=None) -> str:
        out, last = [], 0
        for m in rx.finditer(s):
            if keep is not None and keep(s, m):
                continue
            out.append(s[last:m.start()])
            out.append(f"[{label}]")
            last = m.end()
            counts[label] = counts.get(label, 0) + 1
        out.append(s[last:])
        return "".join(out)

    def card_keep(s: str, m: re.Match[str]) -> bool:
        digits = re.sub(r"\D", "", m.group())
        return not (13 <= len(digits) <= 19 and luhn_ok(digits)) or _fiscal_before(s, m.start())

    def phone_keep(s: str, m: re.Match[str]) -> bool:
        # a bare 10-digit run after "ФН"/"фіскальний" is a fiscal number, not a phone
        return m.group().isdigit() and _fiscal_before(s, m.start())

    def ipn_keep(s: str, m: re.Match[str]) -> bool:
        d = m.group()
        if _IPN_CTX.search(s[max(0, m.start() - 40):m.start()]):
            return False  # explicit keyword → always mask
        if _fiscal_before(s, m.start()):
            return True
        return not (ipn_checksum_ok(d) and ipn_birthdate_plausible(d))

    s = sub(_IBAN, "IBAN", text)
    s = sub(_EMAIL, "EMAIL", s)
    s = sub(_PHONE_INTL, "PHONE", s)
    s = sub(_CARD, "CARD", s, card_keep)
    s = sub(_TEN, "IPN", s, ipn_keep)  # before bare phones: "0..." 10-digit with ІПН keyword is an ІПН
    s = sub(_PHONE, "PHONE", s, phone_keep)
    return s, counts


def mask_obj(obj: Any) -> Any:
    """Recursively mask every string inside dict/list structures (trace events, log extras)."""
    if isinstance(obj, str):
        return mask_pii(obj)[0]
    if isinstance(obj, dict):
        return {k: mask_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [mask_obj(v) for v in obj]
    return obj
