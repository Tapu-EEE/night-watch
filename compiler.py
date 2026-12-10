"""Turns the desk's English rule texts into exact rules with an LLM (Rule Language ยง1.7).

Configure with environment variables:
  LLM_PROVIDER   "openai" (any OpenAI-compatible API: Gemini, Groq, OpenRouter, OpenAI) or "anthropic"
  LLM_API_KEY    your key
  LLM_BASE_URL   default: Gemini's OpenAI-compatible endpoint
  LLM_MODEL      default: gemini-2.5-flash
"""
import asyncio
import json
import os
import re
import time

import httpx

from features import FEATURES
from engine import BUILTINS

PROVIDER = os.environ.get("LLM_PROVIDER", "openai").lower()
API_KEY = os.environ.get("LLM_API_KEY", "")
BASE_URL = os.environ.get("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
MODEL = os.environ.get("LLM_MODEL", "gemini-2.5-flash")
EXTRA = json.loads(os.environ.get("LLM_EXTRA_JSON", "{}") or "{}")
BUDGET = float(os.environ.get("COMPILE_BUDGET_S", "7.0"))

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

_cache = {}          # rule text -> compiled part {when, decision, reason, freeze, stop}
OVERRIDE = {}        # for tests: rule text -> compiled part
if os.environ.get("RULES_OVERRIDE_FILE"):
    with open(os.environ["RULES_OVERRIDE_FILE"], encoding="utf-8") as _f:
        OVERRIDE.update(json.load(_f))
_client = None


class CompileError(Exception):
    pass


KEYWORDS = r"""
EVENT FIELDS (current event; missing if the event doesn't have it):
event.type, event.amount, event.account_id, event.customer.id,
event.customer.segment (STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL),
event.customer.age_band ("18-25"|"26-35"|"36-45"|"46-59"|"60+"),
event.customer.account_age_days, event.customer.last_active_days (days since last active before tonight),
event.customer.avg_monthly_out, event.customer.home_geo, event.geo (where the event was made),
event.device_id, event.rail (NPSB|BEFTN|RTGS|INTERNAL), event.memo (free text on transfer / MFS cash-out),
event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen,
event.agent_id, event.card_id, event.merchant.id, event.merchant.category, event.merchant.country,
event.entry_mode (ONLINE|POS), event.biller_category, event.source (salary payer), event.source_country,
event.success, event.old_device_id, event.new_device_id, event.method, event.beneficiary.account_id,
event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict (FRAUD|LEGIT)
Event type values for event.type: LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER (transfer),
MFS_CASHOUT (MFS cash-out), CARD_TXN (card payment), BILL_PAY (bill payment), SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT.

BUILT-IN FACTS:
account.balance - what the customer could still spend from the account just before this event
txn.hour - hour on a Dhaka clock when the event happened, 0-23
txn.geo_is_home - whether the event's place is exactly the customer's home place (boolean)
txn.amount_pct_of_monthly_avg - amount as a whole percentage of the customer's average monthly outgoing amount
counterparty.is_new - transfer to a payee this customer has never paid before (boolean)
counterparty.first_seen_days - how many days ago the customer first paid this payee
counterparty.confirmed_fraud - analysts have confirmed this payee as a fraudster (boolean)
counterparty.mins_since_beneficiary_add - full minutes since this customer last added this payee as a beneficiary

FEATURES ("outgoing payments" always = transfers, MFS cash-outs, card payments or bill payments).
Windows are "in the N minutes before this event". "excl" = the current event does NOT count, "incl" = the current event ALSO counts.
f.agents_90m - number of different MFS agents among MFS cash-outs of the same account, 90 min, incl
f.bills_20m - number of bill payments of the same account, 20 min, excl
f.card_30m / f.card_cnt_5m / f.card_count_10m / f.card_txn_15m - number of card payments of the same card, 30 / 5 / 10 / 15 min, excl
f.card_max_120m - largest amount among card payments of the same card, 120 min, incl
f.card_max_30m - largest amount among card payments of the same card, 30 min, excl
f.cash_count_60m - number of MFS cash-outs of the same CUSTOMER, 60 min, excl
f.cash_max_45m - largest amount among MFS cash-outs of the same account, 45 min, excl
f.cashouts_10m - number of MFS cash-outs of the same ACCOUNT, 10 min, excl
f.cp_senders_30m - number of different sending accounts among transfers to the same payee account, 30 min, incl
f.cust_amt_60m - sum of amounts over transfers or logins of the same customer, 60 min, excl
f.dev_big_60m - number of transfers or MFS cash-outs of the same device with amount at least 10000, 60 min, excl
f.dev_fail_30m - number of failed logins of the same DEVICE, 30 min, excl
f.dev_people_60m - number of different customers among logins or transfers of the same device, 60 min, excl
f.devices_60m - number of different devices among logins of the same customer, 60 min, excl
f.failed_25m - number of failed logins of the same customer, 25 min, excl
f.failed_logins_20m / f.failed_logins_30m / f.failed_logins_45m / f.failed_logins_60m - number of failed logins of the same customer, 20/30/45/60 min, excl (ONLY these windows and 25 exist)
f.last_memo - memo of the latest earlier transfer of the same account
f.last_out_memo - memo of the latest earlier transfer or MFS cash-out of the same account
f.last_reset_method - method of the latest earlier password reset of the same customer
f.mins_since_device_change - minutes since the latest earlier device change of the customer
f.mins_since_fail - minutes since the customer's latest earlier failed login
f.mins_since_login - minutes since the customer's latest earlier successful login
f.mins_since_out - minutes since the latest earlier outgoing payment of the same account
f.mins_since_reset - minutes since the customer's latest earlier password reset
f.mins_since_sim_swap - minutes since the customer's latest earlier SIM swap
f.new_device - the new device of the customer's latest earlier device change
f.out_cnt_60m - number of outgoing payments of the same account, 60 min, excl
f.out_count_10m / f.out_count_15m / f.out_count_20m / f.out_count_25m / f.out_count_30m - number of outgoing payments of the same account, 10/15/20/25/30 min, excl
f.out_new_sum_90m - sum of amounts over transfers of the same account to never-before-paid payees (first_seen null), 90 min, excl
f.out_sum_30m_inc - sum of amounts over outgoing payments of the same account, 30 min, incl
f.out_sum_15m / f.out_sum_30m / f.out_sum_60m / f.out_sum_90m - sum of amounts over outgoing payments of the same account, 15/30/60/90 min, excl
f.payers_60m - number of different sending accounts among transfers to the same payee account, 60 min, excl
f.senders_15m - number of different sending accounts among transfers to the same payee account, 15 min, incl
f.senders_to_cp_60m - number of different sending accounts among transfers to the same payee account, 60 min, incl
f.small_card_10m - number of card payments of the same card with amount at most 100, 10 min, excl
f.tr_max_60m - largest amount among transfers of the same account, 60 min, excl
"""

SYSTEM = """You compile a bank risk desk's spoken English fraud rules into exact JSON rules.

Condition grammar:
  {"fact": KEYWORD, "op": OP, "value": V} | {"all": [cond,...]} | {"any": [cond,...]} | {"not": cond}
OP is one of: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.

Wording conventions (always followed by the desk):
- "X or more"/"at least X" -> gte; "X or less"/"no more than X" -> lte; "more than X" -> gt; "less than X" -> lt.
- "is not equal to"/"is something other than" -> neq. "it is not the case that ..." -> {"not": ...} over exactly the group it covers.
- "is missing or null" -> is_missing (value null).
- "is one of" -> in; "is none of" -> not_in (value is a list, every element in order, even a list of one).
- "contains any of these, ignoring case: ..." -> contains_any with the list of strings.
- An empty list/group is said explicitly: "one of an empty list of values, which is never true" -> {"op":"in","value":[]};
  "all of an empty list of conditions are met, which is always true" -> {"all": []}; "any of an empty list ..." -> {"any": []}.
- "both A and B" / "all of these" / "three things: ..." -> all. "either A or B" / "any one of these" -> any.
- Numbers appear in digits exactly; keep them as JSON integers (negative allowed). "the string \\"7000\\"" -> "7000" (a string).
  "the number 1" -> 1. true/false -> booleans. null -> null.
- Quoted open-text values (memo words, names, places, categories, methods) are copied EXACTLY, without the quotes, case and Bangla kept.
- Enum values may be said in plain words; map them to the exact value: "sent by RTGS" -> event.rail eq "RTGS";
  "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+";
  "a transfer"/"it's a transfer" -> event.type eq "TRANSFER"; "online card payment" -> event.entry_mode eq "ONLINE".
- "a payee they have never paid before" -> counterparty.is_new eq true.
- Use ONLY the keywords listed below. Pick the single keyword whose meaning matches exactly (event types counted, key such as
  same account / customer / card / device / payee, window length, whether the current event counts, filter).
- If the text mentions something the table does not define (e.g. a risk score, or a window that is not listed such as failed
  logins in 50 minutes), still write a leaf for it, with an invented name starting with "undefined." (e.g. "undefined.failed_logins_50m").
  Never substitute a nearby keyword.
- Include every part of the condition and nothing extra. Do not add any check of your own.

Outcome (said exactly once): decision "approve it" -> APPROVE, "hold it" -> HOLD, "decline it" -> DECLINE.
reason: "as an account takeover" -> ACCOUNT_TAKEOVER, "as mule activity" -> MULE_ACTIVITY,
"as a social engineering scam" -> SOCIAL_ENGINEERING_SCAM, "as card testing" -> CARD_TESTING,
"as a dormant reactivation" -> DORMANT_REACTIVATION, "with no fraud reason" -> NONE.
freeze: true only if it says "freeze the account". stop: true if "don't check any further rules", false if "keep checking the rest".

KEYWORDS:
""" + KEYWORDS + """

EXAMPLE
Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output: {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2}, {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]}, "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false, "stop": false}

Text: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
Output: {"when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}, {"fact": "counterparty.is_new", "op": "eq", "value": true}, {"any": [{"fact": "event.amount", "op": "gte", "value": 50000}, {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}, "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true, "stop": true}

You receive several rules keyed by an index. Reply with ONLY a JSON object: {"rules": {"<index>": {"when": ..., "decision": ..., "reason": ..., "freeze": ..., "stop": ...}, ...}}
"""


# ---------- deterministic outcome reading (outcome words are fixed by the desk) ----------
def outcome_from_text(text):
    t = re.sub(r'"[^"]*"|โ€[^โ€]*โ€', " ", text)   # ignore quoted values
    t = t.lower().replace("โ€", "'").replace("โ€", "'")
    out = {}
    decs = set()
    if re.search(r"\bapprove\b", t):
        decs.add("APPROVE")
    if re.search(r"\bhold\b", t):
        decs.add("HOLD")
    if re.search(r"\bdecline\b", t):
        decs.add("DECLINE")
    if len(decs) == 1:
        out["decision"] = decs.pop()
    reasons = set()
    for phrase, code in (("account takeover", "ACCOUNT_TAKEOVER"), ("mule activity", "MULE_ACTIVITY"),
                         ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"), ("card testing", "CARD_TESTING"),
                         ("dormant reactivation", "DORMANT_REACTIVATION"), ("no fraud reason", "NONE")):
        if phrase in t:
            reasons.add(code)
    if len(reasons) == 1:
        out["reason"] = reasons.pop()
    out["freeze"] = "freeze the account" in t
    has_stop = bool(re.search(r"don'?t check any further rules|do not check any further rules", t))
    has_cont = "keep checking the rest" in t
    if has_stop != has_cont:
        out["stop"] = has_stop
    return out


def _check_cond(c, depth=0):
    if depth > 12 or not isinstance(c, dict):
        raise CompileError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise CompileError("bad group")
        for x in c[k]:
            _check_cond(x, depth + 1)
    elif "not" in c:
        _check_cond(c["not"], depth + 1)
    elif "fact" in c:
        if not isinstance(c["fact"], str) or c.get("op") not in OPS:
            raise CompileError("bad leaf")
        if "value" not in c:
            c["value"] = None
    else:
        raise CompileError("unknown node")


def _finish(part, text):
    if not isinstance(part, dict):
        raise CompileError("no rule")
    det = outcome_from_text(text)
    for k in ("decision", "reason", "freeze", "stop"):
        if k in det:
            part[k] = det[k]
    if part.get("decision") not in DECISIONS or part.get("reason") not in REASONS:
        raise CompileError("bad outcome")
    part["freeze"] = bool(part.get("freeze")) and part["decision"] == "DECLINE"
    part["stop"] = bool(part.get("stop"))
    _check_cond(part.get("when"))
    return {k: part[k] for k in ("when", "decision", "reason", "freeze", "stop")}


def _extract_json(s):
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"```\s*$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j < 0:
        raise CompileError("no json")
    return json.loads(s[i:j + 1])


LAST_ERRORS = []     # recent LLM errors, shown by /selftest and /llmtest


def _note(err):
    LAST_ERRORS.append(f"{time.strftime('%H:%M:%S')} {err}"[:400])
    del LAST_ERRORS[:-8]


def candidate_models():
    out = []
    for m in [MODEL] + [x.strip() for x in os.environ.get("LLM_FALLBACK_MODELS",
              "gemini-3.5-flash-lite,gemini-flash-lite-latest,gemini-3.8-flash,gemini-flash-latest").split(",")]:
        if m and m not in out:
            out.append(m)
    if "googleapis" not in BASE_URL and not os.environ.get("LLM_FALLBACK_MODELS"):
        out = [MODEL]           # fallbacks are Gemini names; only use them on Gemini
    if PROVIDER == "anthropic":
        out = [MODEL]
    return out


def _variants():
    v = []
    for m in candidate_models():
        v.append((m, False))    # plain request (fastest, most compatible)
        v.append((m, True))     # with response_format + LLM_EXTRA_JSON
    return v


BAD = set()       # variants that returned a hard 4xx error
COOL = {}         # variant -> monotonic time until which it is skipped (busy / rate limited / slow)
WORKING = None    # first variant that worked


async def _call_llm(user_msg, timeout, model=None, full=True, system=None):
    global _client
    if _client is None:
        _client = httpx.AsyncClient()
    if not API_KEY:
        raise CompileError("LLM_API_KEY not set")
    model = model or MODEL
    system = system or SYSTEM
    if PROVIDER == "anthropic":
        url = (os.environ.get("LLM_BASE_URL") or "https://api.anthropic.com").rstrip("/") + "/v1/messages"
        body = {"model": model, "max_tokens": 4096, "temperature": 0, "system": system,
                "messages": [{"role": "user", "content": user_msg}]}
        if full:
            body.update(EXTRA)
        r = await _client.post(url, json=body, timeout=timeout,
                               headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01"})
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json()["content"])
    url = BASE_URL + "/chat/completions"
    body = {"model": model, "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_msg}]}
    if full:
        body["response_format"] = {"type": "json_object"}
        body.update(EXTRA)
    r = await _client.post(url, json=body, timeout=timeout,
                           headers={"Authorization": f"Bearer {API_KEY}"})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


async def compile_texts(texts):
    """Compile a list of rule texts. Returns {text: part}. Raises CompileError."""
    global WORKING
    result, todo = {}, []
    for t in texts:
        if t in OVERRIDE:
            result[t] = OVERRIDE[t]
        elif t in _cache:
            result[t] = _cache[t]
        elif t not in todo:
            todo.append(t)
    if not todo:
        return result
    deadline = time.monotonic() + BUDGET
    user = "Compile these rules:\n" + json.dumps({str(i): t for i, t in enumerate(todo)}, ensure_ascii=False, indent=1)
    last_err = None
    while True:
        left = deadline - time.monotonic()
        if left < 0.8:
            break
        now = time.monotonic()
        variants = [v for v in _variants() if v not in BAD and COOL.get(v, 0) <= now]
        if WORKING in variants:
            variants = [WORKING] + [v for v in variants if v != WORKING]
        if not variants:
            variants = [v for v in _variants() if v not in BAD] or _variants()
        model, full = variants[0]
        try:
            raw = await _call_llm(user, timeout=min(left, 6.0), model=model, full=full)
            data = _extract_json(raw)
            rules = data.get("rules", data)
            if isinstance(rules, list):
                rules = {str(i): r for i, r in enumerate(rules)}
            out = {}
            for i, t in enumerate(todo):
                out[t] = _finish(rules.get(str(i)), t)
            WORKING = (model, full)
            for t, p in out.items():
                _cache[t] = p
                result[t] = p
            return result
        except httpx.HTTPStatusError as e:
            last_err = e
            code = e.response.status_code
            _note(f"{model} full={full} HTTP {code}: {e.response.text[:250]}")
            if code == 429 or code >= 500:
                COOL[(model, full)] = time.monotonic() + 30
                if WORKING == (model, full):
                    WORKING = None
            else:
                BAD.add((model, full))
                if WORKING == (model, full):
                    WORKING = None
        except httpx.TimeoutException as e:
            last_err = e
            _note(f"{model} full={full} timeout")
            COOL[(model, full)] = time.monotonic() + 30
            if WORKING == (model, full):
                WORKING = None
        except Exception as e:  # malformed output, network, etc. -> retry while time allows
            last_err = e
            _note(f"{model} full={full} {type(e).__name__}: {e}")
            await asyncio.sleep(0.2)
    raise CompileError(f"compile failed: {last_err!r}")


async def compile_ruleset(rs):
    """rs: ruleset JSON from the desk. Returns compiled ruleset or raises CompileError."""
    rules = rs.get("rules") or []
    enabled_texts = [r.get("text", "") for r in rules if r.get("enabled")]
    parts = await compile_texts(enabled_texts) if enabled_texts else {}
    out = []
    for r in rules:
        if not r.get("enabled"):
            continue
        p = parts[r.get("text", "")]
        out.append({"id": r["id"], "priority": r["priority"], "enabled": True, **p})
    d = rs.get("default") or {}
    return {"version": rs.get("version"),
            "default": {"decision": d.get("decision", "APPROVE"), "reason": d.get("reason", "NONE")},
            "rules": out}


def known_keyword(name):
    return name.startswith("event.") or name in FEATURES or name in BUILTINS
