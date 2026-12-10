import asyncio, json, httpx, time
URL="http://127.0.0.1:8000/decide"
CUST=lambda i:{"id":f"C-{i}","segment":"SALARIED","age_band":"26-35","account_age_days":100,"last_active_days":1,"avg_monthly_out":30000,"home_geo":"Rajshahi"}
RULES={
 "T-HOLDBIG":{"when":{"fact":"event.amount","op":"gte","value":5000},"decision":"HOLD","reason":"MULE_ACTIVITY","freeze":False,"stop":False},
 "T-DECL":{"when":{"all":[{"fact":"event.amount","op":"gte","value":20000},{"fact":"f.out_count_10m","op":"gte","value":1}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":True,"stop":True},
 "T-CF":{"when":{"fact":"counterparty.confirmed_fraud","op":"eq","value":True},"decision":"DECLINE","reason":"SOCIAL_ENGINEERING_SCAM","freeze":False,"stop":True},
 "T-MISC":{"when":{"any":[{"fact":"undefined.risk","op":"gte","value":1},{"not":{"fact":"event.memo","op":"neq","value":"x"}}]},"decision":"APPROVE","reason":"NONE","freeze":False,"stop":False},
}
def ts(m): 
    h,mm=divmod(m,60); return f"2026-12-10T{22+h:02d}:{mm:02d}:00+06:00"
def ev(sid,seq,typ,m,**kw):
    e={"session_id":sid,"seq":seq,"type":typ,"ts":ts(m),"received_at":ts(m)}; e.update(kw); return e
def start(sid,accs,rules,cap=2):
    return ev(sid,1,"SESSION_START",0,config={"night_start":ts(0),"night_end":ts(100),"hold_capacity_per_hour":cap,"gap_timeout_ms":1500,
      "accounts":[{"account_id":a,"customer_id":"C-"+a[2:],"balance":b} for a,b in accs],
      "rules":{"version":"t","default":{"decision":"APPROVE","reason":"NONE"},"rules":[{"id":r,"priority":i,"enabled":True,"text":r} for i,r in enumerate(rules)]}})
def tr(sid,seq,m,acc,amt,cp="X-1",rail="NPSB",fs=None,memo=None):
    return ev(sid,seq,"TRANSFER",m,customer=CUST(acc[2:]),account_id=acc,amount=amt,rail=rail,device_id="D1",geo="Dhaka",
              counterparty={"account_id":cp,"bank":"B","name":"N","first_seen":fs},memo=memo)
async def post(c,e,raw=None):
    r=await c.post(URL,content=raw) if raw is not None else await c.post(URL,json=e)
    return r.status_code, r.json()
def chk(name,got,exp):
    ok = all(got[1].get(k)==v for k,v in exp.items() if k!="status") and got[0]==exp.get("status",200)
    print(("PASS " if ok else "FAIL ")+name, "" if ok else f"-> {got}")
async def main():
    async with httpx.AsyncClient(timeout=15) as c:
        # 1. gap: seq 3 lost; 4 waits 1.5s then processed; late 3 -> STALE
        s="G1"; await post(c,start(s,[("A-1",1000)],[]))
        await post(c,ev(s,2,"SIM_SWAP",1,customer=CUST(1)))
        t0=time.time(); r=await post(c,tr(s,4,5,"A-1",100)); dt=time.time()-t0
        chk(f"gap waited {dt:.2f}s",r,{"decision":"APPROVE","balance_after":900})
        chk("late lost event -> STALE",await post(c,tr(s,3,3,"A-1",100)),{"status":409,"error":"STALE_SEQ"})
        chk("dup of 4 same answer",await post(c,tr(s,4,5,"A-1",100)),{"decision":"APPROVE","balance_after":900})
        chk("mismatch",await post(c,tr(s,4,5,"A-1",101)),{"status":409,"error":"PAYLOAD_MISMATCH"})
        # 2. duplicates while pending + ooo
        s="G2"; await post(c,start(s,[("A-1",1000)],[]))
        a=asyncio.create_task(post(c,tr(s,3,3,"A-1",100))); b=asyncio.create_task(post(c,tr(s,3,3,"A-1",100)))
        await asyncio.sleep(0.05); r2=await post(c,tr(s,2,2,"A-1",50)); ra,rb=await a,await b
        chk("ooo seq2",r2,{"balance_after":950}); chk("pending dup a",ra,{"balance_after":850}); chk("pending dup b",rb,{"balance_after":850})
        # 3. concurrency rush: 30 withdrawals of 100 on 1000
        s="G3"; await post(c,start(s,[("A-1",1000)],[]))
        rs=await asyncio.gather(*[post(c,tr(s,i,1+i//10,"A-1",100)) for i in range(31,1,-1)])
        ap=sum(1 for r in rs if r[1]["decision"]=="APPROVE"); ins=sum(1 for r in rs if r[1]["reason_codes"]==["INSUFFICIENT_FUNDS"])
        print(("PASS " if ap==10 and ins==20 else "FAIL ")+f"rush approve={ap} insufficient={ins}")
        # 4. holds, capacity, verdicts, internal, freeze, confirmed fraud
        s="G4"; await post(c,start(s,[("A-1",50000),("A-2",0)],["T-CF","T-DECL","T-HOLDBIG"],cap=2))
        chk("hold1",await post(c,tr(s,2,1,"A-1",6000,cp="A-2",rail="INTERNAL")),{"decision":"HOLD","balance_after":44000,"reason_codes":["MULE_ACTIVITY"]})
        chk("hold2",await post(c,tr(s,3,2,"A-1",6000,cp="X-9")),{"decision":"HOLD","balance_after":38000})
        chk("cap exceeded",await post(c,tr(s,4,3,"A-1",6000)),{"decision":"APPROVE","reason_codes":["HOLD_CAPACITY_EXCEEDED"],"matched_rules":["T-HOLDBIG"],"balance_after":32000})
        chk("legit verdict",await post(c,ev(s,5,"ANALYST_VERDICT",4,ref_seq=2,verdict="LEGIT")),{"decision":"ACK"})
        chk("fraud verdict",await post(c,ev(s,6,"ANALYST_VERDICT",5,ref_seq=3,verdict="FRAUD")),{"decision":"ACK"})
        chk("A-2 got internal 6000",await post(c,ev(s,7,"SALARY_CREDIT",6,customer=CUST(2),account_id="A-2",amount=1,source="Co")),{"balance_after":6001})
        chk("released 6000 + confirmed fraud payee",await post(c,tr(s,8,7,"A-1",100,cp="X-9")),{"decision":"DECLINE","reason_codes":["SOCIAL_ENGINEERING_SCAM"],"balance_after":38000,"actions":[]})
        chk("decline+freeze",await post(c,tr(s,9,8,"A-1",20000)),{"decision":"DECLINE","actions":[{"type":"FREEZE","account_id":"A-1"}],"balance_after":38000,"matched_rules":["T-DECL"]})
        chk("frozen",await post(c,tr(s,10,9,"A-1",1)),{"decision":"DECLINE","reason_codes":["ACCOUNT_FROZEN"],"matched_rules":[]})
        chk("credit into frozen",await post(c,ev(s,11,"REMITTANCE_IN",10,customer=CUST(1),account_id="A-1",amount=5,source_country="UAE")),{"decision":"APPROVE","balance_after":38005})
        # 5. missing/type semantics
        s="G5"; await post(c,start(s,[("A-1",50000)],["T-MISC"]))
        r=await post(c,tr(s,2,1,"A-1",10)); chk("not(neq on missing memo) -> matches",r,{"matched_rules":["T-MISC"],"facts":{}})
        # 6. validation
        chk("malformed",await post(c,None,raw=b"[1,2]"),{"status":400,"error":"MALFORMED_JSON"})
        chk("unknown session",await post(c,tr("NOPE",2,1,"A-1",10)),{"status":400,"error":"UNKNOWN_SESSION"})
        e=tr("G5",3,2,"A-1",10); del e["rail"]; chk("missing",await post(c,e),{"status":400,"error":"MISSING_FIELD"})
        chk("neg amount",await post(c,tr("G5",3,2,"A-1",-5)),{"status":400,"error":"INVALID_FIELD"})
        chk("unknown acct",await post(c,tr("G5",3,2,"A-9",5)),{"status":400,"error":"UNKNOWN_ACCOUNT"})
        chk("internal unknown cp",await post(c,tr("G5",3,2,"A-1",5,cp="A-77",rail="INTERNAL")),{"status":400,"error":"UNKNOWN_ACCOUNT"})
        e=tr("G5",3,2,"A-1",5); e["type"]="FOO"; chk("unknown type",await post(c,e),{"status":400,"error":"UNKNOWN_TYPE"})
        e=tr("G5",3,2,"A-1",5); e["ts"]="2026-12-10 22:00"; chk("bad ts",await post(c,e),{"status":400,"error":"INVALID_FIELD"})
        chk("seq3 still usable after invalids",await post(c,tr("G5",3,2,"A-1",5)),{"decision":"APPROVE"})
asyncio.run(main())
