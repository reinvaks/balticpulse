"""Contract-specific delayed futures feed. Session time is not a trade timestamp."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import pandas as pd
import requests
import fuel_contracts as fc

SPECS = {"ICE gasoil":("ICEEUR","ULS","Low Sulphur Gasoil","0.25"),
         "RBOB":("NYMEX","RB","RBOB Gasoline","0.0001"),
         "Brent":("ICEEUR","BRN","Brent Crude","0.01")}
FILE = Path(__file__).with_name("data") / "fuel_months.json"
CODES = "FGHJKMNQUVXZ"


def symbol_for(key, month):
    return SPECS[key][1]+CODES[month.month-1]+str(month.year)


def valid(key, item, now):
    exchange, prefix, description, tick = SPECS[key]
    try:
        month = pd.Timestamp(item["month"])
        expiry = pd.to_datetime(str(item["expiration"]),format="%Y%m%d",utc=True)
        session = pd.Timestamp(item["time"],unit="s",tz="UTC")
        seen = pd.Timestamp(item["seen"])
        return (item["name"] == symbol_for(key,month) and item["exchange"] == exchange
                and description.lower() in item["description"].lower()
                and item["currency"] == "USD" and fc.valid_price(item["close"],tick)
                and item["minmov"]/item["pricescale"] == float(tick)
                and expiry.normalize() >= now.normalize()
                and -80 <= (expiry.tz_localize(None)-month).days <= 31
                and now-pd.Timedelta(days=7) <= session <= seen <= now+pd.Timedelta(minutes=2)
                and item["volume"] > 0)
    except (ValueError,TypeError,KeyError,ZeroDivisionError,OverflowError):
        return False


def quote(job):
    key, month = job
    symbol = symbol_for(key,month)
    fields = "name,description,close,update_mode,pricescale,minmov,exchange,currency,time,expiration,volume"
    try:
        rsp = requests.get("https://scanner.tradingview.com/symbol",params={
            "symbol": SPECS[key][0]+":"+symbol,"fields":fields},timeout=(6,12))
        rsp.raise_for_status()
        row = rsp.json()
        now = pd.Timestamp.now(tz="UTC")
        row.update(month=month.strftime("%Y-%m-%d"),seen=now.isoformat())
        if valid(key,row,now):
            return key,row
    except (requests.RequestException,ValueError,AttributeError) as exc:
        print(symbol,type(exc).__name__)
    return key,None


def fetch():
    first = pd.Timestamp.now(tz="UTC").normalize().replace(day=1)
    jobs = [(k,m) for k in SPECS for m in pd.date_range(first,periods=9,freq="MS") if m>first or k=="ICE gasoil"]
    data = {k:[] for k in SPECS}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for key,row in pool.map(quote,jobs):
            if row:
                data[key].append(row)
    return data


def saved():
    try:
        return json.loads(FILE.read_text())
    except (OSError,ValueError):
        return {}


def combine(*feeds):
    now = pd.Timestamp.now(tz="UTC")
    result = {}
    for key in SPECS:
        rows = {}
        for feed in feeds:
            for r in feed.get(key,[]):
                if not valid(key,r,now):
                    continue
                prev = rows.get(r["month"])
                if not prev or (r["time"],r["seen"]) > (prev["time"],prev["seen"]):
                    rows[r["month"]] = r
        result[key] = [rows[m] for m in sorted(rows)]
    return result


if __name__ == "__main__":
    live = fetch()
    data = combine(saved(),live)
    for k in SPECS:
        print(k,len(live[k]),"fresh contracts",len(data[k]),"valid contracts")
    FILE.parent.mkdir(exist_ok=True)
    if any(data.values()):
        FILE.write_text(json.dumps(data,sort_keys=True,indent=2)+"\n")
    if not all(live.values()):
        raise SystemExit("Some feeds failed")
