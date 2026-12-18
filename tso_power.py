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


def fetch_tso(name):
    try:
        rsp = requests.get(FI_URL if name == "Fingrid" else AST_URL, timeout=(4, 9))
        rsp.raise_for_status()
        values = parse_fingrid(rsp.json()) if name == "Fingrid" else parse_ast(rsp.content)
        if not any(values.values()):
            return {}, "näidud puuduvad"
        return values, None
    except requests.HTTPError as error:
        return {}, f"HTTP {error.response.status_code}"
    except (ValueError, KeyError, TypeError, requests.RequestException) as error:
        return {}, type(error).__name__ + ": " + str(error)[:110]
