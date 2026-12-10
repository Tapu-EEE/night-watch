import asyncio, json, sys, httpx
URL = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8000"
async def send(client, d, res):
    r = await client.post(URL + "/decide", json=d["event"])
    g = {k: v for k, v in r.json().items() if k != "explanation"}
    e = {k: v for k, v in d["body"].items() if k != "explanation"}
    ok = r.status_code == d["status"] and g == e
    res.append(ok)
    print(f"seq {d['event'].get('seq')}: {'OK ' if ok else 'BAD'}", "" if ok else f"\n  exp {d['status']} {e}\n  got {r.status_code} {g}")
async def main():
    night = json.load(open(sys.argv[1], encoding="utf-8"))
    ds, res = night["deliveries"], []
    async with httpx.AsyncClient(timeout=10) as c:
        i = 0
        while i < len(ds):
            if ds[i]["wave"] == "seq":
                await send(c, ds[i], res); i += 1
            else:
                j = i
                while j < len(ds) and ds[j]["wave"] == ds[i]["wave"]: j += 1
                ts = []
                for k in range(i, j):
                    ts.append(asyncio.create_task(send(c, ds[k], res))); await asyncio.sleep(0.05)
                await asyncio.gather(*ts); i = j
    print(f"{sum(res)}/{len(res)} correct")
asyncio.run(main())
