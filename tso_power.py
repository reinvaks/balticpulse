"""Timestamped, measured power from public TSO dashboards."""
import re
import pandas as pd
import requests
from lxml import html

FI_URL = "https://www.fingrid.fi/api/graph/power-system-state?language=en"
AST_URL = "https://www.ast.lv/en/content/power-system-state-0"
FIELDS = {"Production": "production_mw", "Total consumption": "consumption_mw"}


def _stamp(value, zone):
    if not value:
        raise ValueError("Missing source timestamp")
    t = pd.to_datetime(value, dayfirst=not bool(re.match(r"^\d{4}-", value)), errors="raise")
    if t.tzinfo is None:
        t = t.tz_localize(zone)
    return t.tz_convert("UTC").isoformat()


def _reading(number, stamp, source):
    v = float(number)
    if not 0 <= v < 100000:
        raise ValueError("Invalid MW")
    return {"mw": v, "time": stamp, "source": source}


def parse_fingrid(payload):
    if payload.get("AreValuesValid") is not True:
        raise ValueError("Fingrid flags the values as invalid")
    stamp = _stamp(payload["LastModified"], "Europe/Helsinki")
    return {"FI": {field: _reading(payload[k], stamp, "Fingrid")
                   for k, field in (("Production", "production_mw"), ("Consumption", "consumption_mw"))
                   if payload.get(k) is not None}}


def parse_ast(body):
    doc = html.fromstring(body)
    for table in doc.xpath("//table"):
        rows = [[c.text_content().strip() for c in r.xpath("./th|./td")] for r in table.xpath(".//tr")]
        header = next((r for r in rows if {"EE","LV","LT","FI"}.issubset(r)), None)
        if not header:
            continue
        block = table.getparent()
        for _ in range(3):
            if block is None:
                break
            match = re.search(r"Updated:\s*(\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}(?::\d{2})?)", block.text_content())
            if match:
                break
            block = block.getparent()
        if not match:
            raise ValueError("AST table has no readable observation time")
        stamp = _stamp(match.group(1), "Europe/Riga")
        result = {}
        for r in rows:
            if not r or r[0] not in FIELDS or len(r) != len(header):
                continue
            for region in ("EE", "LV", "LT", "FI"):
                val = re.sub(r"\s+", "", r[header.index(region)]).replace(",", ".")
                if re.fullmatch(r"\d+(?:\.\d+)?", val):
                    result.setdefault(region, {})[FIELDS[r[0]]] = _reading(val, stamp, "AST")
        if result:
            return result
    raise ValueError("No AST production/consumption table")


STATNETT_URL = "https://driftsdata.statnett.no/restapi/ProductionConsumption/GetLatestDetailedOverview"


def parse_statnett(payload):
    """Use country-specific observation times. Never use global MeasuredAt."""
    result = {}
    groups = ("NuclearData", "HydroData", "ThermalData", "WindData", "NotSpecifiedData")
    tables = {k: {v.get("countryCode"): v for v in payload.get(k, []) if v.get("countryCode")}
              for k in (*groups, "ProductionData", "ConsumptionData")}

    def number(row):
        text = re.sub(r"\s+", "", str(row.get("value", ""))).replace(",", ".")
        return float(text) if re.fullmatch(r"\d+(?:\.\d+)?", text) else None

    def when(row):
        stamp = pd.to_datetime(row.get("measuredAt"), errors="coerce")
        return None if pd.isna(stamp) or stamp.tzinfo is None else stamp.tz_convert("UTC")

    for area in ("EE", "LV", "LT", "FI"):
        pair = {}
        load = tables["ConsumptionData"].get(area, {})
        value, t = number(load), when(load)
        if value is not None and t is not None:
            pair["consumption_mw"] = _reading(value, t.isoformat(), "Statnett")
        total = tables["ProductionData"].get(area, {})
        value, t = number(total), when(total)
        if value is not None and t is None:
            # The total often lacks a timestamp. Use only a consistent breakdown.
            parts = [tables[k].get(area, {}) for k in groups]
            parts = [p for p in parts if number(p) is not None]
            stamps = {when(p) for p in parts}
            if len(stamps) == 1 and None not in stamps and abs(sum(number(p) for p in parts) - value) <= (len(parts)+1)*0.5:
                t = stamps.pop()
        if value is not None and t is not None:
            pair["production_mw"] = _reading(value, t.isoformat(), "Statnett (hinnang)")
        if pair:
            result[area] = pair
    return result


def fetch_tso(name):
    try:
        url = {"Fingrid": FI_URL, "AST": AST_URL, "Statnett": STATNETT_URL}[name]
        params = {"timestamp": int(pd.Timestamp.now(tz="UTC").floor("min").timestamp()*1000)} if name == "Statnett" else None
        rsp = requests.get(url, params=params, timeout=(10, 15))
        rsp.raise_for_status()
        if name == "Statnett":
            values = parse_statnett(rsp.json())
        else:
            values = parse_fingrid(rsp.json()) if name == "Fingrid" else parse_ast(rsp.content)
        if not any(values.values()):
            return {}, "näidud puuduvad"
        return values, None
    except requests.HTTPError as error:
        return {}, f"HTTP {error.response.status_code}"
    except (ValueError, KeyError, TypeError, AttributeError, requests.RequestException) as error:
        return {}, type(error).__name__ + ": " + str(error)[:110]
