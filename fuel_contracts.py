"""Validate exchange contracts before caching. Never substitute CFD prices."""
import json
from decimal import Decimal
from pathlib import Path
import re
import pandas as pd
from lxml import html
import fuel_data as fd

FILE = Path(__file__).with_name("data") / "fuel_contracts.json"
RULES = {"ICE gasoil": ({"ICE","ICE Futures Europe"}, "0.25", "LGO1!"),
         "RBOB": ({"CME","NYMEX"}, "0.0001", "RB!")}


def valid_price(price, tick):
    try:
        v = Decimal(str(price))
        return v.is_finite() and 0 < v < 100000 and v % Decimal(tick) == 0
    except ArithmeticError:
        return False


def validated(name, rows, now):
    exchanges, tick, reference = RULES[name]
    prefix = fd.FUT[name][1]
    result = {}
    check = None
    for row in rows:
        if not isinstance(row, dict) or row.get("isCfd") is not False:
            continue
        if row.get("exchangeName") not in exchanges or row.get("currency") != "USD":
            continue
        sym = str(row.get("symbol"))
        match = re.fullmatch(prefix + r"([1-9]|1[0-2])", sym)
        if not match and sym != reference:
            continue
        try:
            t = int(row["lastUpdateTime"])
            if not now - 7*86400000 <= t <= now + 60000:
                continue
        except (ValueError,TypeError,KeyError,OverflowError):
            continue
        if not valid_price(row.get("last"), tick):
            continue
        if sym == reference:
            check = float(row["last"]), t
            continue
        pos = int(match[1])
        if pos in result and result[pos]["lastUpdateTime"] >= t:
            continue
        result[pos] = dict(symbol=sym, last=float(row["last"]), lastUpdateTime=t,
                           exchangeName=row["exchangeName"], currency="USD", isCfd=False)
    if 1 not in result:
        return []
    first = result[1]
    if check and abs(check[1]-first["lastUpdateTime"]) < 900000 and abs(check[0]/first["last"]-1) > 0.02:
        return []
    return [result[i] for i in sorted(result)]


def now_ms():
    return int(pd.Timestamp.now(tz="UTC").timestamp()*1000)


def parse(name, raw):
    doc = html.fromstring(raw)
    obj = json.loads(doc.xpath('//script[@id="__NEXT_DATA__"]/text()')[0])
    def walk(v):
        if isinstance(v, dict):
            if isinstance(v.get("relatives"),list):
                yield from v["relatives"]
            for x in v.values():
                yield from walk(x)
        elif isinstance(v, list):
            for x in v:
                yield from walk(x)
    return validated(name, walk(obj), now_ms())


def fetch():
    return fd.collect(fd.FUT, lambda n:parse(n,fd.get(fd.INV+fd.FUT[n][0])))


def saved():
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
        return {k:validated(k,data.get(k,[]),now_ms()) for k in RULES}
    except (OSError,ValueError,TypeError,AttributeError):
        return {}


def choose(name, *options):
    candidates = [validated(name, o.get(name, []), now_ms()) for o in options]
    return max(candidates, key=lambda a:(a[0]["lastUpdateTime"],len(a)) if a else (0,0))


def frame(name, rows):
    return pd.DataFrame([{"Tarnejärk":int(r["symbol"].split("c")[-1]),"Tähis":r["symbol"],
                          fd.FUT[name][2]:r["last"],
                          "Hinna aeg Eestis":pd.Timestamp(r["lastUpdateTime"], unit="ms", tz="UTC").tz_convert(fd.TZ).strftime("%d.%m.%Y %H:%M")}
                         for r in rows])


if __name__ == "__main__":
    previous, fresh = saved(), fetch()
    output = {k:choose(k,fresh,previous) for k in RULES}
    for k in RULES:
        print(k, "received", len(fresh.get(k,[])), "retained", len(output[k]))
    if any(output.values()):
        FILE.parent.mkdir(exist_ok=True)
        FILE.write_text(json.dumps(output,indent=2,sort_keys=True)+"\n", encoding="utf-8")
    if not all(fresh.get(k) for k in RULES):
        raise SystemExit("Incomplete exchange data, retained previous quotes")
