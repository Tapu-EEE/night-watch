"""Night Watch - real-time rule engine for Byte City Bank (RUET CSE Fest 2K27 AI Hackathon).

Run with ONE worker (all state is in memory):
    uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
"""
import asyncio
import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import compiler
from engine import dhaka_dt, run_ruleset, ts_epoch
from validation import MONEY_IN, MONEY_OUT, Invalid, validate

log = logging.getLogger("nightwatch")
app = FastAPI()
sessions = {}

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def canon(ev):
    e = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(e, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def ack():
    return 200, dict(ACK, reason_codes=["NONE"], matched_rules=[], actions=[])


class Session:
    def __init__(self, ev):
        cfg = ev["config"]
        self.sid = ev["session_id"]
        self.cfg = cfg
        self.gap = cfg["gap_timeout_ms"] / 1000.0
        self.cap = cfg["hold_capacity_per_hour"]
        self.accounts = {a["account_id"]: a for a in cfg["accounts"]}
        self.available = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen = set()
        self.holds = {}            # seq -> {"amount", "account", "event", "open"}
        self.holds_used = {}       # "YYYY-MM-DD HH" -> count
        self.fraud_payees = set()
        self.history = []          # [(event, ts_epoch)] processed, in seq order
        self.processed = {}        # seq -> event
        self.rules = None          # compiled ruleset or None
        self.default = dict(cfg["rules"].get("default") or {"decision": "APPROVE", "reason": "NONE"})
        self.next_seq = 2
        self.pending = {}          # seq -> [event, future, compile_task or None]
        self.responses = {}        # seq -> (status, body)
        self.payloads = {}         # seq -> canonical payload
        self.timer = None
        self.timer_seq = None
        self.waiting_compile = False

    # ------------------------------------------------------------ ordering
    def drain(self):
        while self.next_seq in self.pending:
            entry = self.pending[self.next_seq]
            ev, fut, task = entry
            if task is not None and not task.done():
                if not self.waiting_compile:
                    self.waiting_compile = True
                    task.add_done_callback(lambda _t: self._compile_done())
                break
            del self.pending[self.next_seq]
            try:
                status, body = self.process(ev, task)
            except Exception:
                log.exception("processing failed")
                status, body = 200, dict(ACK)
            self.responses[ev["seq"]] = (status, body)
            if not fut.done():
                fut.set_result((status, body))
            self.next_seq += 1
        self._arm_timer()

    def _compile_done(self):
        self.waiting_compile = False
        self.drain()

    def _arm_timer(self):
        blocked = bool(self.pending) and self.next_seq not in self.pending
        if not blocked:
            if self.timer:
                self.timer.cancel()
            self.timer, self.timer_seq = None, None
            return
        if self.timer is not None and self.timer_seq == self.next_seq:
            return  # already waiting for this gap
        if self.timer:
            self.timer.cancel()
        self.timer_seq = self.next_seq
        self.timer = asyncio.get_running_loop().call_later(self.gap, self._give_up, self.next_seq)

    def _give_up(self, seq):
        self.timer, self.timer_seq = None, None
        if self.next_seq == seq and seq not in self.pending:
            self.next_seq += 1
        self.drain()

    # ------------------------------------------------------------ processing (no awaits here!)
    def process(self, ev, task):
        typ = ev["type"]
        seq = ev["seq"]
        if typ == "RULES_UPDATE":
            res = None
            try:
                res = task.result()
            except Exception as e:
                log.warning("RULES_UPDATE compile failed: %r", e)
            self._record(ev)
            if res is None:
                return 422, {"error": "COMPILATION_FAILED"}
            self.rules = res
            self.default = res["default"]
            return ack()
        if typ in MONEY_IN:
            return self._money_in(ev)
        if typ in MONEY_OUT:
            return self._money_out(ev)
        if typ == "ANALYST_VERDICT":
            self._verdict(ev)
        self._record(ev)
        return ack()

    def _record(self, ev):
        self.history.append((ev, ts_epoch(ev["ts"])))
        self.processed[ev["seq"]] = ev

    def _money_in(self, ev):
        acc = ev["account_id"]
        self.available[acc] += ev["amount"]
        self._record(ev)
        return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                     "balance_after": self.available[acc],
                     "explanation": f"Incoming {ev['type']} of {ev['amount']} Taka credited; money coming in "
                                    f"is always approved without rules."}

    def _money_out(self, ev):
        acc, amt = ev["account_id"], ev["amount"]
        if acc in self.frozen:
            self._record(ev)
            return 200, {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                         "actions": [], "balance_after": self.available[acc],
                         "explanation": f"Account {acc} is frozen, so every money-out event is declined."}
        if self.available[acc] < amt:
            self._record(ev)
            return 200, {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                         "actions": [], "balance_after": self.available[acc],
                         "explanation": f"Available balance {self.available[acc]} is lower than the amount {amt}."}
        if self.rules is not None:
            decision, reasons, matched, freeze, facts, _ = run_ruleset(self.rules, ev, self)
        else:
            decision, reasons, matched, freeze, facts = (self.default["decision"], [self.default["reason"]],
                                                         [], False, {})
        expl = []
        if matched:
            expl.append(f"Matched rule(s) {', '.join(matched)} -> {decision} {reasons}.")
        else:
            expl.append(f"No rule matched; ruleset default {decision} {reasons}.")
        if decision == "HOLD":
            hour = dhaka_dt(ev["ts"]).strftime("%Y-%m-%d %H")
            if self.holds_used.get(hour, 0) >= self.cap:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                expl.append("Analyst hold capacity for this hour is used up, so the HOLD becomes APPROVE.")
            else:
                self.holds_used[hour] = self.holds_used.get(hour, 0) + 1
        actions = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": acc}]
            self.frozen.add(acc)
            expl.append(f"A matched DECLINE rule freezes account {acc}.")
        if decision == "APPROVE":
            self.available[acc] -= amt
            if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
                self.available[ev["counterparty"]["account_id"]] += amt
        elif decision == "HOLD":
            self.available[acc] -= amt
            self.holds[ev["seq"]] = {"amount": amt, "account": acc, "event": ev, "open": True}
        if facts:
            expl.append("Facts: " + ", ".join(f"{k}={v}" for k, v in facts.items()) + ".")
        self._record(ev)
        return 200, {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
                     "actions": actions, "balance_after": self.available[acc], "facts": facts,
                     "explanation": " ".join(expl)}

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        h = self.holds.get(ref)
        if h is not None and h["open"] and ref < ev["seq"]:
            h["open"] = False
            if ev["verdict"] == "FRAUD":
                self.available[h["account"]] += h["amount"]
            else:
                e = h["event"]
                if e["type"] == "TRANSFER" and e["rail"] == "INTERNAL":
                    self.available[e["counterparty"]["account_id"]] += h["amount"]
        if ev["verdict"] == "FRAUD":
            e = self.processed.get(ref)
            if e is not None and e.get("type") == "TRANSFER":
                self.fraud_payees.add(e["counterparty"]["account_id"])


def err(status, code):
    return JSONResponse({"error": code}, status_code=status)


def reply(status, body):
    return JSONResponse(body, status_code=status)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def root():
    return {"service": "Night Watch", "status": "ok"}


async def start_session(ev):
    sid = ev["session_id"]
    s = Session(ev)
    s.payloads[1] = canon(ev)
    fut = asyncio.get_running_loop().create_future()
    s.start_future = fut
    sessions[sid] = s
    try:
        s.rules = await compiler.compile_ruleset(ev["config"]["rules"])
        s.default = s.rules["default"]
        res = ack()
    except Exception as e:
        log.warning("SESSION_START compile failed: %r", e)
        res = (422, {"error": "COMPILATION_FAILED"})
    s._record(ev)
    s.responses[1] = res
    fut.set_result(res)
    s.drain()
    return res


@app.post("/decide")
async def decide(req: Request):
    raw = await req.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return err(400, "MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err(400, "MALFORMED_JSON")
    try:
        validate(ev)
    except Invalid as e:
        return err(400, e.code)

    sid, seq, typ = ev["session_id"], ev["seq"], ev["type"]
    s = sessions.get(sid)

    if typ == "SESSION_START" and s is None:
        st, body = await start_session(ev)
        return reply(st, body)
    if s is None:
        return err(400, "UNKNOWN_SESSION")

    if typ in MONEY_IN or typ in MONEY_OUT:
        if ev["account_id"] not in s.accounts:
            return err(400, "UNKNOWN_ACCOUNT")
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in s.accounts:
            return err(400, "UNKNOWN_ACCOUNT")

    c = canon(ev)
    if seq in s.payloads:
        if s.payloads[seq] != c:
            return err(409, "PAYLOAD_MISMATCH")
        if seq in s.responses:
            return reply(*s.responses[seq])
        if seq == 1:
            st, body = await asyncio.shield(s.start_future)
            return reply(st, body)
        fut = s.pending[seq][1]
    elif seq < s.next_seq:
        return err(409, "STALE_SEQ")
    else:
        if typ == "SESSION_START":
            # a second SESSION_START with another seq; treat like any event in order
            pass
        fut = asyncio.get_running_loop().create_future()
        task = None
        if typ == "RULES_UPDATE":
            task = asyncio.ensure_future(compiler.compile_ruleset(ev["rules"]))
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        s.payloads[seq] = c
        s.pending[seq] = [ev, fut, task]
        s.drain()

    st, body = await asyncio.shield(fut)
    return reply(st, body)
