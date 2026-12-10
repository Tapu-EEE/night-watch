"""Feature definitions (keyword table, Rule Language §2) and their computation."""
from datetime import datetime

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

KEY_PATHS = {
    "account": ("account_id",),
    "customer": ("customer", "id"),
    "card": ("card_id",),
    "device": ("device_id",),
    "payee": ("counterparty", "account_id"),
}

MISSING = object()


def get_path(ev, path):
    cur = ev
    for p in path:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return MISSING
    if cur is None:
        return MISSING
    return cur


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def same(a, b):
    """Equality with strict JSON types (bool != number)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if is_int(a) or isinstance(a, float):
        return (is_int(b) or isinstance(b, float)) and a == b
    return type(a) == type(b) and a == b


def typed_key(v):
    return (type(v).__name__, repr(v))


def F(types, key, agg, window=None, inc=False, field=None, flt=None, empty=0):
    return dict(types=types, key=key, agg=agg, window=window, inc=inc,
                field=field, flt=flt, empty=empty)


def f_success_false(e):
    return get_path(e, ("success",)) is False


def f_success_true(e):
    return get_path(e, ("success",)) is True


def f_amount_gte_10000(e):
    a = get_path(e, ("amount",))
    return is_int(a) and a >= 10000


def f_amount_lte_100(e):
    a = get_path(e, ("amount",))
    return is_int(a) and a <= 100


def f_first_seen_missing(e):
    return get_path(e, ("counterparty", "first_seen")) is MISSING


FEATURES = {
    "f.agents_90m": F(("MFS_CASHOUT",), "account", "distinct", 90, True, ("agent_id",)),
    "f.bills_20m": F(("BILL_PAY",), "account", "count", 20),
    "f.card_30m": F(("CARD_TXN",), "card", "count", 30),
    "f.card_cnt_5m": F(("CARD_TXN",), "card", "count", 5),
    "f.card_count_10m": F(("CARD_TXN",), "card", "count", 10),
    "f.card_max_120m": F(("CARD_TXN",), "card", "max", 120, True, empty=None),
    "f.card_max_30m": F(("CARD_TXN",), "card", "max", 30, empty=None),
    "f.card_txn_15m": F(("CARD_TXN",), "card", "count", 15),
    "f.cash_count_60m": F(("MFS_CASHOUT",), "customer", "count", 60),
    "f.cash_max_45m": F(("MFS_CASHOUT",), "account", "max", 45, empty=None),
    "f.cashouts_10m": F(("MFS_CASHOUT",), "account", "count", 10),
    "f.cp_senders_30m": F(("TRANSFER",), "payee", "distinct", 30, True, ("account_id",)),
    "f.cust_amt_60m": F(("TRANSFER", "LOGIN"), "customer", "sum", 60),
    "f.dev_big_60m": F(("TRANSFER", "MFS_CASHOUT"), "device", "count", 60, flt=f_amount_gte_10000),
    "f.dev_fail_30m": F(("LOGIN",), "device", "count", 30, flt=f_success_false),
    "f.dev_people_60m": F(("LOGIN", "TRANSFER"), "device", "distinct", 60, False, ("customer", "id")),
    "f.devices_60m": F(("LOGIN",), "customer", "distinct", 60, False, ("device_id",)),
    "f.failed_25m": F(("LOGIN",), "customer", "count", 25, flt=f_success_false),
    "f.last_memo": F(("TRANSFER",), "account", "last", field=("memo",), empty=None),
    "f.last_out_memo": F(("TRANSFER", "MFS_CASHOUT"), "account", "last", field=("memo",), empty=None),
    "f.last_reset_method": F(("PASSWORD_RESET",), "customer", "last", field=("method",), empty=None),
    "f.mins_since_device_change": F(("DEVICE_CHANGE",), "customer", "since", empty=None),
    "f.mins_since_fail": F(("LOGIN",), "customer", "since", flt=f_success_false, empty=None),
    "f.mins_since_login": F(("LOGIN",), "customer", "since", flt=f_success_true, empty=None),
    "f.mins_since_out": F(OUT4, "account", "since", empty=None),
    "f.mins_since_reset": F(("PASSWORD_RESET",), "customer", "since", empty=None),
    "f.mins_since_sim_swap": F(("SIM_SWAP",), "customer", "since", empty=None),
    "f.new_device": F(("DEVICE_CHANGE",), "customer", "last", field=("new_device_id",), empty=None),
    "f.out_cnt_60m": F(OUT4, "account", "count", 60),
    "f.out_new_sum_90m": F(("TRANSFER",), "account", "sum", 90, flt=f_first_seen_missing),
    "f.out_sum_30m_inc": F(OUT4, "account", "sum", 30, True),
    "f.payers_60m": F(("TRANSFER",), "payee", "distinct", 60, False, ("account_id",)),
    "f.senders_15m": F(("TRANSFER",), "payee", "distinct", 15, True, ("account_id",)),
    "f.senders_to_cp_60m": F(("TRANSFER",), "payee", "distinct", 60, True, ("account_id",)),
    "f.small_card_10m": F(("CARD_TXN",), "card", "count", 10, flt=f_amount_lte_100),
    "f.tr_max_60m": F(("TRANSFER",), "account", "max", 60, empty=None),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = F(("LOGIN",), "customer", "count", _n, flt=f_success_false)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = F(OUT4, "account", "count", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = F(OUT4, "account", "sum", _n)


def compute_feature(name, ev, t, history):
    """history: list of (event, ts_epoch) already processed, in seq order.
    Returns value or None (missing)."""
    spec = FEATURES[name]
    kp = KEY_PATHS[spec["key"]]
    key = get_path(ev, kp)
    if key is MISSING:
        return None
    types, flt, agg = spec["types"], spec["flt"], spec["agg"]

    def qualifies(e):
        if e.get("type") not in types:
            return False
        k = get_path(e, kp)
        if k is MISSING or not same(k, key):
            return False
        if flt is not None and not flt(e):
            return False
        return True

    if agg in ("last", "since"):
        for e, te in reversed(history):
            if qualifies(e):
                if agg == "since":
                    return int((t - te) // 60)
                v = get_path(e, spec["field"])
                return None if v is MISSING else v
        return None

    lo = t - spec["window"] * 60
    items = [e for e, te in history if lo <= te <= t and qualifies(e)]
    if spec["inc"] and qualifies(ev):
        items.append(ev)

    if agg == "count":
        return len(items)
    if agg == "distinct":
        vals = set()
        for e in items:
            v = get_path(e, spec["field"])
            if v is not MISSING:
                vals.add(typed_key(v))
        return len(vals)
    amounts = [a for a in (get_path(e, ("amount",)) for e in items) if is_int(a)]
    if agg == "sum":
        return sum(amounts)
    if agg == "max":
        return max(amounts) if amounts else None
    raise ValueError(agg)
