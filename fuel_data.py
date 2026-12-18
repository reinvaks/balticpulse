"""Retail, spot and futures price adapters for BalticPulse."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo
import json
import re
import pandas as pd
import requests
from lxml import html

TZ = ZoneInfo("Europe/Tallinn")
ARCHIVE = Path(__file__).with_name("data") / "fuel_daily.csv"
COUNTRIES = {"EE":"🇪🇪 Eesti", "LV":"🇱🇻 Läti", "LT":"🇱🇹 Leedu", "FI":"🇫🇮 Soome"}
DAILY = {
    "EE": ("https://xydata.ee/kutus/", "Diislikütuse hind", "Bensiin 95 hind", "Kütusehinnad uuendatud"),
    "LV": ("https://xydata.lv/degviela/", "Dīzeļdegvielas cena", "Benzīns 95 cena", "Degvielas cenas atjaunotas"),
    "LT": ("https://xydata.lt/kuras/", "Dyzelino kaina", "Benzino 95 kaina", "Kuro kainos atnaujintos"),
    "FI": ("https://xydata.fi/polttoaine/", "Dieselin hinta", "Bensiini 95 hinta", "Polttoaineiden hinnat päivitetty"),
}
EC = "https://energy.ec.europa.eu/data-and-analysis/weekly-oil-bulletin_en"
EIA = "https://www.eia.gov/dnav/pet/hist_xls/"
SPOT = {"Brent":"RBRTEd", "WTI":"RWTCd", "Bensiin · NY":"EER_EPMRU_PF4_Y35NY_DPGD",
        "Diisel · NY":"EER_EPD2DXL0_PF4_Y35NY_DPGD"}
FUT = {"ICE gasoil":("london-gas-oil","LGOc","USD/t"), "RBOB":("gasoline-rbob","RBc","USD/gal")}
INV = "https://www.investing.com/commodities/"
COLS = ["date","area","petrol","diesel"]


def get(url):
    response = requests.get(url, timeout=(8, 24))
    response.raise_for_status()
    return response.content


def parse_daily(area, raw):
    _, diesel, petrol, updated = DAILY[area]
    doc = html.fromstring(raw.decode("utf-8-sig"))
    text = " ".join(" ".join(doc.xpath("//body//text()[not(ancestor::script or ancestor::style)]")).split())
    def price(label):
        m = re.search(re.escape(label) + r"\s+(\d[.,]\d{2,3})\s*€", text, re.I)
        if not m or not 0.3 < float(m[1].replace(",", ".")) < 8:
            raise ValueError(label)
        return float(m[1].replace(",", "."))
    stamp = re.search(re.escape(updated) + r":\s*(\d{2}\.\d{2}\.\d{4})", text, re.I)
    if not stamp:
        raise ValueError("Missing date")
    day = datetime.strptime(stamp[1], "%d.%m.%Y").date()
    if day > datetime.now(TZ).date():
        raise ValueError("Future observation")
    return [day.isoformat(), area, price(petrol), price(diesel)]


def collect(keys, fn):
    results = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {k:pool.submit(fn,k) for k in keys}
        for k, task in jobs.items():
            try:
                results[k] = task.result()
            except Exception as exc:
                print("Fuel source", k, type(exc).__name__)
    return results


def daily():
    rows = collect(DAILY, lambda area: parse_daily(area, get(DAILY[area][0])))
    df = pd.DataFrame(list(rows.values()), columns=COLS)
    if ARCHIVE.exists():
        df = pd.concat([pd.read_csv(ARCHIVE),df], ignore_index=True)
    return df.drop_duplicates(["area","date"], keep="last").sort_values(["date","area"])


def parse_ec(raw):
    from openpyxl import load_workbook
    book = load_workbook(BytesIO(raw), read_only=True, data_only=True)
    rows = book["Prices with taxes"].values
    headers = next(rows)
    indexes = {area:[headers.index(area+"_price_with_tax_"+kind) for kind in ("euro95","diesel")] for area in DAILY}
    values = []
    for row in rows:
        if not isinstance(row[0], datetime):
            continue
        for area, cols in indexes.items():
            prices = [v/1000 if isinstance(v,(float,int)) and v>0 else None for v in (row[i] for i in cols)]
            if any(prices):
                values.append([row[0].date().isoformat(),area,*prices])
    book.close()
    return pd.DataFrame(values, columns=COLS).sort_values(["date","area"])


def weekly():
    links = html.fromstring(get(EC)).xpath("//a/@href")
    url = next(urljoin(EC,link) for link in links if "history" in link.lower() and ".xlsx" in link.lower())
    if not url.startswith("https://energy.ec.europa.eu/"):
        raise ValueError("EC workbook URL")
    return parse_ec(get(url))


def spot_series(name):
    df = pd.read_excel(BytesIO(get(EIA + SPOT[name] + ".xls")), sheet_name=1, skiprows=2)
    if "Dollars per " not in str(df.columns[1]):
        raise ValueError("EIA units")
    frame = df.iloc[:,:2].copy()
    frame.columns = ["date",name]
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame[name] = pd.to_numeric(frame[name], errors="coerce")
    return frame.dropna().set_index("date")[name]


def parse_futures(raw, name):
    _, prefix, unit = FUT[name]
    doc = html.fromstring(raw)
    obj = json.loads(doc.xpath('//script[@id="__NEXT_DATA__"]/text()')[0])
    def find(node):
        if isinstance(node, dict):
            if isinstance(node.get("relatives"), list):
                yield from node["relatives"]
            for v in node.values():
                yield from find(v)
    rows = []
    for r in find(obj):
        m = re.fullmatch(prefix+r"([1-9]|1[0-2])", r.get("symbol",""))
        if not m or r.get("isCfd") is not False or r.get("currency")!="USD" or not r.get("lastUpdateTime") or not r.get("last"):
            continue
        stamp = pd.Timestamp(int(r["lastUpdateTime"]), unit="ms", tz="UTC").tz_convert(TZ)
        rows.append([int(m[1]), r["symbol"], float(r["last"]), stamp.strftime("%d.%m.%Y %H:%M")])
    return pd.DataFrame(rows,columns=["Tarnejärk","Tähis",unit,"Hinna aeg Eestis"]).drop_duplicates("Tarnejärk").sort_values("Tarnejärk")


if __name__ == "__main__":
    df = daily()
    if df.empty:
        raise RuntimeError("No observations")
    ARCHIVE.parent.mkdir(exist_ok=True)
    df.to_csv(ARCHIVE, index=False)
    print(df.groupby("area").tail(1))
    weekly_file = ARCHIVE.with_name("fuel_weekly.csv")
    history = weekly()
    if set(history.area) == set(DAILY) and (not weekly_file.exists() or history.date.max() >= pd.read_csv(weekly_file).date.max()):
        history.to_csv(weekly_file, index=False, float_format="%.6f")
