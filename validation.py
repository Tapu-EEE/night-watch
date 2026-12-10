"""Request validation (Problem Statement §7, §8.4). Returns an error code or None."""
import re
from datetime import datetime, date

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

# field -> kind
TYPE_FIELDS = {
    "ANALYST_VERDICT": {"ref_seq": "seqint", "verdict": "verdict"},
    "BENEFICIARY_ADD": {"customer": "customer", "beneficiary": "beneficiary"},
    "BILL_PAY": {"customer": "customer", "account_id": "str", "amount": "amount", "biller_category": "str"},
    "CARD_TXN": {"customer": "customer", "account_id": "str", "amount": "amount", "card_id": "str",
                 "merchant": "merchant", "entry_mode": "entry_mode"},
    "DEVICE_CHANGE": {"customer": "customer", "old_device_id": "str", "new_device_id": "str"},
    "LOGIN": {"customer": "customer", "device_id": "str", "geo": "str", "success": "bool"},
    "MFS_CASHOUT": {"customer": "customer", "account_id": "str", "amount": "amount", "agent_id": "str",
                    "geo": "str", "memo": "memo"},
    "PASSWORD_RESET": {"customer": "customer", "device_id": "str", "method": "str"},
    "REMITTANCE_IN": {"customer": "customer", "account_id": "str", "amount": "amount", "source_country": "str"},
    "RULES_UPDATE": {"rules": "ruleset"},
    "SALARY_CREDIT": {"customer": "customer", "account_id": "str", "amount": "amount", "source": "str"},
    "SESSION_END": {},
    "SESSION_START": {"config": "config"},
    "SIM_SWAP": {"customer": "customer"},
    "TRANSFER": {"customer": "customer", "account_id": "str", "amount": "amount", "rail": "rail",
                 "device_id": "str", "geo": "str", "counterparty": "counterparty", "memo": "memo"},
}


class Invalid(Exception):
    def __init__(self, code):
        self.code = code


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def valid_ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        return False
    try:
        datetime.fromisoformat(v)
        return True
    except ValueError:
        return False


def need(obj, field):
    if not isinstance(obj, dict) or field not in obj or obj[field] is None:
        raise Invalid("MISSING_FIELD")
    return obj[field]


def check_str(v):
    if not isinstance(v, str):
        raise Invalid("INVALID_FIELD")


def check_nonneg_int(v):
    if not is_int(v) or v < 0:
        raise Invalid("INVALID_FIELD")


def check_obj(v):
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD")


def check_customer(c):
    check_obj(c)
    check_str(need(c, "id"))
    if need(c, "segment") not in SEGMENTS:
        raise Invalid("INVALID_FIELD")
    if need(c, "age_band") not in AGE_BANDS:
        raise Invalid("INVALID_FIELD")
    check_nonneg_int(need(c, "account_age_days"))
    check_nonneg_int(need(c, "last_active_days"))
    check_nonneg_int(need(c, "avg_monthly_out"))
    check_str(need(c, "home_geo"))


def check_counterparty(c):
    check_obj(c)
    for f in ("account_id", "bank", "name"):
        check_str(need(c, f))
    if "first_seen" not in c:
        raise Invalid("MISSING_FIELD")
    fs = c["first_seen"]
    if fs is not None:
        if not isinstance(fs, str) or not DATE_RE.match(fs):
            raise Invalid("INVALID_FIELD")
        try:
            date.fromisoformat(fs)
        except ValueError:
            raise Invalid("INVALID_FIELD")


def check_beneficiary(c):
    check_obj(c)
    for f in ("account_id", "bank", "name"):
        check_str(need(c, f))


def check_merchant(c):
    check_obj(c)
    for f in ("id", "category", "country"):
        check_str(need(c, f))


def check_ruleset(r):
    check_obj(r)
    need(r, "version")
    d = need(r, "default")
    check_obj(d)
    rules = need(r, "rules")
    if not isinstance(rules, list):
        raise Invalid("INVALID_FIELD")


def check_config(c):
    check_obj(c)
    for f in ("night_start", "night_end"):
        if not valid_ts(need(c, f)):
            raise Invalid("INVALID_FIELD")
    check_nonneg_int(need(c, "hold_capacity_per_hour"))
    g = need(c, "gap_timeout_ms")
    if not is_int(g) or g <= 0:
        raise Invalid("INVALID_FIELD")
    accs = need(c, "accounts")
    if not isinstance(accs, list):
        raise Invalid("INVALID_FIELD")
    for a in accs:
        check_obj(a)
        check_str(need(a, "account_id"))
        check_str(need(a, "customer_id"))
        if not is_int(need(a, "balance")):
            raise Invalid("INVALID_FIELD")
    check_ruleset(need(c, "rules"))


def check_field(kind, ev, field):
    if kind == "memo":
        v = ev.get(field)
        if v is not None and not isinstance(v, str):
            raise Invalid("INVALID_FIELD")
        return
    v = need(ev, field)
    if kind == "str":
        check_str(v)
    elif kind == "amount":
        if not is_int(v) or v <= 0:
            raise Invalid("INVALID_FIELD")
    elif kind == "seqint":
        if not is_int(v) or v < 1:
            raise Invalid("INVALID_FIELD")
    elif kind == "bool":
        if not isinstance(v, bool):
            raise Invalid("INVALID_FIELD")
    elif kind == "rail":
        if v not in RAILS:
            raise Invalid("INVALID_FIELD")
    elif kind == "entry_mode":
        if v not in ENTRY_MODES:
            raise Invalid("INVALID_FIELD")
    elif kind == "verdict":
        if v not in VERDICTS:
            raise Invalid("INVALID_FIELD")
    elif kind == "customer":
        check_customer(v)
    elif kind == "counterparty":
        check_counterparty(v)
    elif kind == "beneficiary":
        check_beneficiary(v)
    elif kind == "merchant":
        check_merchant(v)
    elif kind == "config":
        check_config(v)
    elif kind == "ruleset":
        check_ruleset(v)


def validate(ev):
    """Raise Invalid(code) for a structurally invalid event."""
    sid = need(ev, "session_id")
    check_str(sid)
    seq = need(ev, "seq")
    if not is_int(seq) or seq < 1:
        raise Invalid("INVALID_FIELD")
    t = need(ev, "type")
    if not isinstance(t, str):
        raise Invalid("INVALID_FIELD")
    if t not in TYPE_FIELDS:
        raise Invalid("UNKNOWN_TYPE")
    for f in ("ts", "received_at"):
        if not valid_ts(need(ev, f)):
            raise Invalid("INVALID_FIELD")
    if datetime.fromisoformat(ev["received_at"]) < datetime.fromisoformat(ev["ts"]):
        raise Invalid("INVALID_FIELD")
    for field, kind in TYPE_FIELDS[t].items():
        check_field(kind, ev, field)
