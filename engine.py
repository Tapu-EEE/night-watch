"""Rule evaluation and built-in facts (Rule Language §1.3-1.5)."""
import unicodedata
from datetime import datetime, date, timedelta, timezone

from features import FEATURES, MISSING, compute_feature, get_path, is_int, same

DHAKA = timezone(timedelta(hours=6))

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def ts_epoch(s):
    return datetime.fromisoformat(s).timestamp()


def dhaka_dt(s):
    return datetime.fromisoformat(s).astimezone(DHAKA)


class FactContext:
    """Computes (and memoises) facts for one event that reached the rule engine."""

    def __init__(self, ev, session):
        self.ev = ev
        self.s = session
        self.t = ts_epoch(ev["ts"])
        self.cache = {}

    def get(self, name):
        if name not in self.cache:
            self.cache[name] = self._compute(name)
        return self.cache[name]

    def _compute(self, name):
        ev, s = self.ev, self.s
        if not isinstance(name, str):
            return MISSING
        if name.startswith("event."):
            parts = name[6:].split(".")
            if not all(parts):
                return MISSING
            return get_path(ev, parts)
        if name in FEATURES:
            v = compute_feature(name, ev, self.t, s.history)
            return MISSING if v is None else v
        if name not in BUILTINS:
            return MISSING
        typ = ev["type"]
        if name == "account.balance":
            return s.available[ev["account_id"]]
        if name == "txn.hour":
            return dhaka_dt(ev["ts"]).hour
        if name == "txn.geo_is_home":
            g = get_path(ev, ("geo",))
            if g is MISSING:
                return MISSING
            home = get_path(ev, ("customer", "home_geo"))
            return home is not MISSING and g == home
        if name == "txn.amount_pct_of_monthly_avg":
            avg = ev["customer"]["avg_monthly_out"]
            return (ev["amount"] * 100) // max(1, avg)
        if typ != "TRANSFER":
            return MISSING
        cp = ev["counterparty"]
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return MISSING
            return (dhaka_dt(ev["ts"]).date() - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp["account_id"] in s.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            cid = ev["customer"]["id"]
            for e, te in reversed(s.history):
                if (e.get("type") == "BENEFICIARY_ADD"
                        and get_path(e, ("customer", "id")) == cid
                        and get_path(e, ("beneficiary", "account_id")) == cp["account_id"]):
                    return int((self.t - te) // 60)
            return MISSING
        return MISSING


def _num(v):
    return is_int(v) or isinstance(v, float)


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(op, fv, value):
    if op == "is_missing":
        return fv is MISSING or fv is None
    if fv is MISSING or fv is None:
        return False
    if op == "eq":
        return same(fv, value)
    if op == "neq":
        # false on type mismatch
        if isinstance(fv, bool) or isinstance(value, bool):
            if not (isinstance(fv, bool) and isinstance(value, bool)):
                return False
        elif _num(fv) or _num(value):
            if not (_num(fv) and _num(value)):
                return False
        elif type(fv) != type(value):
            return False
        return not same(fv, value)
    if op in ("gt", "gte", "lt", "lte"):
        if not _num(fv) or isinstance(fv, bool) or not _num(value) or isinstance(value, bool):
            return False
        return {"gt": fv > value, "gte": fv >= value, "lt": fv < value, "lte": fv <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(same(fv, x) for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fv, str) or not isinstance(value, list):
            return False
        nf = _norm(fv)
        return any(isinstance(x, str) and _norm(x) in nf for x in value)
    return False


def eval_cond(c, ctx):
    if not isinstance(c, dict):
        return False
    if "all" in c:
        return all(eval_cond(x, ctx) for x in (c["all"] or []))
    if "any" in c:
        return any(eval_cond(x, ctx) for x in (c["any"] or []))
    if "not" in c:
        return not eval_cond(c["not"], ctx)
    if "fact" in c:
        return eval_leaf(c.get("op"), ctx.get(c["fact"]), c.get("value"))
    return False


def facts_read(c, out):
    if isinstance(c, dict):
        if "all" in c:
            for x in c["all"] or []:
                facts_read(x, out)
        elif "any" in c:
            for x in c["any"] or []:
                facts_read(x, out)
        elif "not" in c:
            facts_read(c["not"], out)
        elif "fact" in c and isinstance(c["fact"], str):
            out.append(c["fact"])
    return out


def run_ruleset(compiled, ev, session):
    """compiled: {"default": {...}, "rules": [ {id, priority, enabled, when, decision, reason, freeze, stop} ]}
    Returns (decision, reason_codes, matched_ids, freeze_flag, facts_dict)."""
    ctx = FactContext(ev, session)
    default = compiled["default"]
    rules = sorted((r for r in compiled["rules"] if r["enabled"]),
                   key=lambda r: (r["priority"], r["id"]))
    # facts every enabled rule reads (built-ins and features only)
    names = []
    for r in rules:
        facts_read(r["when"], names)
    facts = {}
    for n in names:
        if n in BUILTINS or n in FEATURES:
            v = ctx.get(n)
            facts[n] = None if v is MISSING else v

    matched = []
    for r in rules:
        if eval_cond(r["when"], ctx):
            matched.append(r)
            if r["stop"]:
                break
    if not matched:
        return default["decision"], [default["reason"]], [], False, facts, ctx
    decision = max((r["decision"] for r in matched), key=lambda d: SEVERITY[d])
    reasons = []
    for r in matched:
        if r["reason"] != "NONE" and r["reason"] not in reasons:
            reasons.append(r["reason"])
    if not reasons:
        reasons = ["NONE"]
    freeze = any(r["decision"] == "DECLINE" and r["freeze"] for r in matched)
    return decision, reasons, [r["id"] for r in matched], freeze, facts, ctx
