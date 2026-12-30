from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from importlib import reload
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from tso_power import fetch_tso
import energy_sources as _energy_sources

APP_BUILD_VERSION = "16.1.10"

# Streamlit can rerun the entry point while retaining previously imported modules.
if getattr(_energy_sources, "BUILD_VERSION", None) != APP_BUILD_VERSION:
    _energy_sources = reload(_energy_sources)

from dashboard_refresh import DashboardRefresh
from policy_view import render_policy
from data_quality import SourceHealth, assess as assess_source, mask as mask_source, human_age as dq_human_age
from energy_sources import (
    SourceStatus,
    fetch_elering_prices,
    fetch_elering_system,
    fetch_gas_storage,
    fetch_entsoe_generation_by_type,
    fetch_entsoe_estonia_flows,
    fetch_entsoe_baltic_flows,
    fetch_entsoe_actual_load,
    fetch_eex_ngp_current,
    fetch_eex_ngp_history,
    fetch_eia_brent,
    fetch_eex_eua_auction,
)

TALLINN = ZoneInfo("Europe/Tallinn")
REGIONS = ["EE", "LV", "LT", "FI"]
BALTICS = ["EE", "LV", "LT"]
DASHBOARD_REGIONS = [*BALTICS, "FI"]
COUNTRY_FLAGS = {"EE": "🇪🇪", "LV": "🇱🇻", "LT": "🇱🇹", "FI": "🇫🇮"}


def flag_label(value: str) -> str:
    """Use flags for country codes in visible labels; keep source identifiers intact."""
    for separator in ("–", "→"):
        if separator in value:
            return separator.join(COUNTRY_FLAGS.get(part, part) for part in value.split(separator))
    return COUNTRY_FLAGS.get(value, value)

st.set_page_config(page_title="🇪🇪🇱🇻🇱🇹🇫🇮 BalticPulse | Energy Market Dashboard", page_icon="🇪🇪", layout="wide", initial_sidebar_state="expanded")

if getattr(_energy_sources, "BUILD_VERSION", None) != APP_BUILD_VERSION:
    st.error(
        f"BalticPulse failiversioonide konflikt: energy.app.py={APP_BUILD_VERSION}, "
        f"energy_sources.py={getattr(_energy_sources, 'BUILD_VERSION', 'vana/puudub')}. "
        "Laadi GitHubi kõik sama versiooni BalticPulse failid üle ja tee Streamlit Cloudis Reboot app."
    )
    st.stop()

def secret(name: str) -> str:
    try:
        return str(st.secrets.get(name, "") or "")
    except Exception:
        return ""


def source_badge(label: str, ok: bool | None = None, detail: str | None = None, *, level: str | None = None) -> None:
    """Compact source-health row: green=OK, yellow=partial/stale, red=failed."""
    if level is None:
        level = "ok" if ok else "error"
    icon = {"ok": "🟢", "warning": "🟡", "error": "🔴"}.get(level, "⚪")
    st.caption(f"{icon} {label}" + (f" — {detail}" if detail else ""))


def status_level(status, *, has_data: bool = True, age_min: float | None = None, warn_after_min: float | None = None) -> str:
    if not getattr(status, "ok", False):
        return "error"
    if not has_data:
        return "warning"
    if warn_after_min is not None and age_min is not None and age_min > warn_after_min:
        return "warning"
    note = str(getattr(status, "note", "") or "").lower()
    if any(k in note for k in ("fallback", "partial", "stale", "older", "mirror")):
        return "warning"
    return "ok"


def status_detail(status, *, age_text: str | None = None, extra: str | None = None) -> str:
    parts = []
    if age_text and age_text != "—":
        parts.append(f"andmed {age_text} vanad")
    if getattr(status, "status_code", None) is not None:
        parts.append(f"HTTP {status.status_code}")
    msg = getattr(status, "error", None) or getattr(status, "note", None)
    if msg:
        parts.append(str(msg))
    if extra:
        parts.append(extra)
    return " · ".join(parts) or "OK"


def newest_age_minutes(df: pd.DataFrame, *columns: str) -> float | None:
    if df is None or df.empty:
        return None
    for col in columns:
        if col in df.columns:
            vals = pd.to_datetime(df[col], utc=True, errors="coerce").dropna()
            if not vals.empty:
                latest_past = vals[vals <= pd.Timestamp.now(tz="UTC")]
                ts = latest_past.max() if not latest_past.empty else vals.min()
                return age_minutes(ts)
    return None

def fmt_age(ts) -> str:
    if ts is None or pd.isna(ts):
        return "—"
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    age = pd.Timestamp.now(tz="UTC") - t.tz_convert("UTC")
    mins = max(0, int(age.total_seconds() // 60))
    if mins < 60:
        return f"{mins} min"
    return f"{mins // 60} h {mins % 60} min"


def age_minutes(ts) -> float | None:
    if ts is None or pd.isna(ts):
        return None
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return max(0.0, (pd.Timestamp.now(tz="UTC") - t.tz_convert("UTC")).total_seconds() / 60.0)

def is_fresh(ts, max_minutes: float) -> bool:
    a = age_minutes(ts)
    return a is not None and a <= max_minutes

def _snapshot_updated_at(payload: dict):
    if not isinstance(payload, dict):
        return None
    return pd.to_datetime(payload.get("updated_at"), utc=True, errors="coerce")


def _snapshot_is_fresh(payload: dict, max_minutes: float) -> bool:
    ts = _snapshot_updated_at(payload)
    return pd.notna(ts) and is_fresh(ts, max_minutes)


def render_health_badge(health: SourceHealth) -> None:
    age_txt = dq_human_age(health.age_minutes)
    connection = "otseühendus" if health.direct else ("snapshot" if health.state == "SNAPSHOT" else "peegel/mirror")
    detail = f"{health.state} · {connection} · {age_txt}"
    if health.detail:
        detail += f" · {health.detail}"
    source_badge(
        health.name,
        detail=detail,
        level=("ok" if health.state == "LIVE" else "warning" if health.state in ("SNAPSHOT","MIRROR","STALE") else "error"),
    )



def load_short_prices():
    now = datetime.now(timezone.utc)
    return fetch_elering_prices(now - timedelta(days=1), now + timedelta(days=2))


def published_day_ahead_prices(prices: pd.DataFrame, now_local: datetime) -> pd.DataFrame:
    """Only show tomorrow after publication and a complete day for every region."""
    if prices.empty:
        return prices
    tomorrow = now_local.date() + timedelta(days=1)
    if now_local.hour < 14:
        return prices[prices["time_local"].dt.date != tomorrow].copy()

    start = pd.Timestamp(datetime.combine(tomorrow, datetime.min.time()), tz=TALLINN)
    end = start + pd.DateOffset(days=1)
    for region in REGIONS:
        times = prices.loc[
            (prices["region"] == region) & (prices["time_local"].dt.date == tomorrow),
            "time_utc",
        ].dropna().drop_duplicates().sort_values()
        if len(times) < 2:
            break
        step = times.diff().dropna().median()
        # Nord Pool may publish 15-minute or hourly MTUs. Require a full,
        # gap-free day, including the 23/25-hour daylight-saving days.
        if step not in (pd.Timedelta(minutes=15), pd.Timedelta(hours=1)):
            break
        if times.iloc[0] != start.tz_convert("UTC") or times.iloc[-1] + step != end.tz_convert("UTC"):
            break
        if not times.diff().dropna().eq(step).all():
            break
    else:
        return prices
    return prices[prices["time_local"].dt.date != tomorrow].copy()


def brent_spot_is_recent(observed, today) -> bool:
    """Allow the latest two business days for a daily EIA spot observation."""
    date = pd.to_datetime(observed, errors="coerce")
    if pd.isna(date):
        return False
    days = pd.bdate_range(date.normalize(), pd.Timestamp(today))
    return date.date() <= today and len(days) <= 3



@st.cache_data(persist="disk", max_entries=12)
def load_electricity_price_history(days: int, as_of_day: str):
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(days))
    chunks = []
    cur = start
    step = timedelta(days=31)
    while cur < end:
        nxt = min(cur + step, end)
        chunks.append((cur, nxt))
        cur = nxt

    frames, errors = [], []
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(chunks)))) as pool:
        futures = [pool.submit(fetch_elering_prices, x, y) for x, y in chunks]
        for fut in futures:
            try:
                df, stx = fut.result()
                if not df.empty:
                    frames.append(df)
                if not stx.ok and stx.error:
                    errors.append(stx.error)
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

    if not frames:
        return pd.DataFrame(), errors

    df = pd.concat(frames, ignore_index=True).drop_duplicates(["region", "timestamp"])
    return df.sort_values(["region", "time_utc"]), errors


@st.cache_data(ttl=900, max_entries=4)
def load_gas_ngp_history(as_of_day: str):
    areas = ["TTF", "LVA-EST", "FIN", "LTU"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(areas, pool.map(fetch_eex_ngp_history, areas)))


def _price_interval_hours(group: pd.DataFrame) -> pd.Series:
    g = group.sort_values("time_utc")
    hours = (g["time_utc"].shift(-1) - g["time_utc"]).dt.total_seconds() / 3600.0
    hours = hours.where((hours >= 0.20) & (hours <= 1.10))
    fallback = hours.dropna().tail(16).median()
    if pd.isna(fallback):
        fallback = 1.0
    return hours.fillna(float(fallback))


def electricity_monthly_summary(df: pd.DataFrame, months: int = 12) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()

    x = df.copy()
    x["time_local"] = pd.to_datetime(x["time_local"], errors="coerce")
    x = x.dropna(subset=["time_local", "price", "region"])
    now = pd.Timestamp.now(tz=TALLINN)
    cutoff = now - pd.DateOffset(months=months)
    x = x[x["time_local"].between(cutoff, now)]

    rows = []
    for region, g in x.groupby("region"):
        g = g.sort_values("time_utc").copy()
        g["duration_h"] = _price_interval_hours(g)
        g["month"] = g["time_local"].dt.strftime("%Y-%m")
        total_value = total_hours = 0.0
        for month, m in g.groupby("month", sort=True):
            denom = m["duration_h"].sum()
            value = (m["price"] * m["duration_h"]).sum()
            mean = value / denom if denom > 0 else m["price"].mean()
            ytd = float("nan")
            if month.startswith(f"{now.year}-"):
                total_value += value
                total_hours += denom
                if total_hours > 0:
                    ytd = total_value / total_hours
            min_row = m.loc[m["price"].idxmin()]
            max_row = m.loc[m["price"].idxmax()]
            rows.append({
                "Kuu": month,
                "Piirkond": region,
                "Keskmine €/MWh": float(mean),
                "Aasta algusest €/MWh": ytd,
                "Min €/MWh": float(min_row["price"]),
                "Min aeg": min_row["time_local"],
                "Max €/MWh": float(max_row["price"]),
                "Max aeg": max_row["time_local"],
            })

    return pd.DataFrame(rows).sort_values(["Kuu", "Piirkond"], ascending=[False, True]) if rows else pd.DataFrame()


def gas_monthly_summary(history_by_area: dict, months: int = 12) -> pd.DataFrame:
    rows = []
    cutoff = pd.Timestamp.now().normalize() - pd.DateOffset(months=months)

    for area, payload in history_by_area.items():
        df, status = payload
        if df.empty:
            continue
        x = df.copy()
        x["date"] = pd.to_datetime(x["date"], errors="coerce")
        x = x.dropna(subset=["date", "price_eur_mwh"])
        x = x[x["date"] >= cutoff]
        x["month"] = x["date"].dt.to_period("M").astype(str)

        for month, m in x.groupby("month"):
            min_row = m.loc[m["price_eur_mwh"].idxmin()]
            max_row = m.loc[m["price_eur_mwh"].idxmax()]
            rows.append({
                "Kuu": month,
                "Piirkond": area,
                "Keskmine €/MWh": float(m["price_eur_mwh"].mean()),
                "Min €/MWh": float(min_row["price_eur_mwh"]),
                "Min kuupäev": min_row["date"].date(),
                "Max €/MWh": float(max_row["price_eur_mwh"]),
                "Max kuupäev": max_row["date"].date(),
            })

    return pd.DataFrame(rows).sort_values(["Kuu", "Piirkond"], ascending=[False, True]) if rows else pd.DataFrame()


def _history_days(label: str) -> int:
    return {"1 nädal": 7, "1 kuu": 31, "1 aasta": 366, "5 aastat": 1826}[label]



def _system_history_days(label: str) -> int:
    return {
        "48 tundi": 2,
        "1 nädal": 7,
        "1 kuu": 31,
        "1 aasta": 366,
        "5 aastat": 1826,
    }[label]


def _chunk_ranges(start: datetime, end: datetime, chunk_days: int):
    cur = start
    step = timedelta(days=chunk_days)
    while cur < end:
        nxt = min(cur + step, end)
        yield cur, nxt
        cur = nxt


@st.cache_data(ttl=21600)
def load_elering_system_history(days: int):
    """Historical EE production/load from Elering, fetched in bounded chunks.

    No interpolation or synthetic values. Failed chunks are reported.
    """
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(days))
    # Longer Elering requests are split to avoid oversized CSV responses.
    chunk_days = 31 if days > 31 else max(2, days)
    frames, errors = [], []

    ranges = list(_chunk_ranges(start, end, chunk_days))
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(ranges)))) as pool:
        futs = [pool.submit(fetch_elering_system, x, y) for x, y in ranges]
        for fut in futs:
            try:
                df, stx = fut.result()
                if not df.empty:
                    frames.append(df)
                if not stx.ok and stx.error:
                    errors.append(stx.error)
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

    if not frames:
        return pd.DataFrame(), errors

    df = pd.concat(frames, ignore_index=True)
    if "time_utc" in df.columns:
        df["time_utc"] = pd.to_datetime(df["time_utc"], utc=True, errors="coerce")
        df = df.dropna(subset=["time_utc"]).drop_duplicates("time_utc").sort_values("time_utc")
        df["time_local"] = df["time_utc"].dt.tz_convert(TALLINN)
    return df, errors


@st.cache_data(ttl=21600)
def load_entsoe_system_history(token: str, region: str, days: int):
    """Historical actual generation/load from ENTSO-E for one Baltic bidding zone.

    Requests are chunked. For long periods, raw data are later aggregated in the UI;
    no values are fabricated.
    """
    if not token:
        return pd.DataFrame(), pd.DataFrame(), ["ENTSOE_API_KEY puudub"]

    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(days=int(days))

    # ENTSO-E can reject oversized actual-data windows. 31-day chunks are conservative
    # and still allow 5-year on-demand retrieval without changing source semantics.
    chunk_days = 31
    ranges = list(_chunk_ranges(start, end, chunk_days))
    gen_frames, load_frames, errors = [], [], []

    def _one(x, y):
        gdf, gst = fetch_entsoe_generation_by_type(token, x, y, region)
        ldf, lst = fetch_entsoe_actual_load(token, x, y, region)
        return gdf, gst, ldf, lst

    with ThreadPoolExecutor(max_workers=min(6, max(1, len(ranges)))) as pool:
        futs = [pool.submit(_one, x, y) for x, y in ranges]
        for fut in futs:
            try:
                gdf, gst, ldf, lst = fut.result()
                if not gdf.empty:
                    gen_frames.append(gdf)
                if not ldf.empty:
                    load_frames.append(ldf)
                if not gst.ok and gst.error:
                    errors.append(f"generation: {gst.error}")
                if not lst.ok and lst.error:
                    errors.append(f"load: {lst.error}")
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

    g = pd.concat(gen_frames, ignore_index=True) if gen_frames else pd.DataFrame()
    l = pd.concat(load_frames, ignore_index=True) if load_frames else pd.DataFrame()

    if not g.empty:
        g["time_utc"] = pd.to_datetime(g["time_utc"], utc=True, errors="coerce")
        g = g.dropna(subset=["time_utc", "generation_mw"])
        g = g.drop_duplicates(["time_utc", "technology"]).sort_values("time_utc")
        g["time_local"] = g["time_utc"].dt.tz_convert(TALLINN)

    if not l.empty:
        l["time_utc"] = pd.to_datetime(l["time_utc"], utc=True, errors="coerce")
        l = l.dropna(subset=["time_utc", "load_mw"]).drop_duplicates("time_utc").sort_values("time_utc")
        l["time_local"] = l["time_utc"].dt.tz_convert(TALLINN)

    return g, l, errors


def _build_system_history_chart(region: str, elering_df: pd.DataFrame, gen_df: pd.DataFrame, load_df: pd.DataFrame):
    """Normalize actual system history into Tootmine/Tarbimine/Taastuvtootmine lines."""
    parts = []

    # Production: EE prefers Elering actual; if absent, use ENTSO-E actual generation total.
    _ee_prod_added = False
    if region == "EE" and elering_df is not None and not elering_df.empty and "production_mw" in elering_df.columns:
        p = elering_df[["time_utc", "time_local", "production_mw"]].copy()
        p["MW"] = pd.to_numeric(p["production_mw"], errors="coerce")
        p = p.dropna(subset=["MW"])
        if not p.empty:
            p["series"] = "Tootmine"
            parts.append(p[["time_utc", "time_local", "MW", "series"]])
            _ee_prod_added = True
    if (region != "EE" or not _ee_prod_added) and gen_df is not None and not gen_df.empty:
        p = (
            gen_df.groupby(["time_utc", "time_local"], as_index=False)["generation_mw"]
            .sum()
            .rename(columns={"generation_mw": "MW"})
        )
        p["series"] = "Tootmine"
        parts.append(p[["time_utc", "time_local", "MW", "series"]])

    # Consumption: EE prefers Elering actual; otherwise ENTSO-E A65.
    _ee_cons_added = False
    if region == "EE" and elering_df is not None and not elering_df.empty and "consumption_mw" in elering_df.columns:
        c = elering_df[["time_utc", "time_local", "consumption_mw"]].copy()
        c["MW"] = pd.to_numeric(c["consumption_mw"], errors="coerce")
        c = c.dropna(subset=["MW"])
        if not c.empty:
            c["series"] = "Tarbimine"
            parts.append(c[["time_utc", "time_local", "MW", "series"]])
            _ee_cons_added = True
    if (region != "EE" or not _ee_cons_added) and load_df is not None and not load_df.empty:
        c = load_df[["time_utc", "time_local", "load_mw"]].copy()
        c["MW"] = pd.to_numeric(c["load_mw"], errors="coerce")
        c["series"] = "Tarbimine"
        parts.append(c[["time_utc", "time_local", "MW", "series"]].dropna(subset=["MW"]))

    # Renewable actual generation from ENTSO-E A75 only.
    if gen_df is not None and not gen_df.empty:
        renewable_names = {
            "Biomass", "Geothermal", "Hydro Run-of-river and poundage",
            "Hydro Water Reservoir", "Marine", "Other renewable",
            "Solar", "Wind Offshore", "Wind Onshore",
        }
        rg = gen_df[gen_df["technology"].isin(renewable_names)]
        if not rg.empty:
            rr = (
                rg.groupby(["time_utc", "time_local"], as_index=False)["generation_mw"]
                .sum()
                .rename(columns={"generation_mw": "MW"})
            )
            rr["series"] = "Taastuvtootmine"
            parts.append(rr[["time_utc", "time_local", "MW", "series"]])

    if not parts:
        return pd.DataFrame()
    return pd.concat(parts, ignore_index=True).dropna(subset=["time_utc", "MW"]).sort_values("time_utc")


def _aggregate_system_history(chart: pd.DataFrame, period_label: str) -> pd.DataFrame:
    if chart.empty:
        return chart
    x = chart.copy()
    # Keep operational detail for short periods. Aggregate long periods to daily
    # actual averages to make the graph readable and computationally light.
    if period_label in ("1 aasta", "5 aastat"):
        x["date"] = pd.to_datetime(x["time_local"]).dt.date
        x = (
            x.groupby(["date", "series"], as_index=False)["MW"]
            .mean()
            .rename(columns={"date": "time_local"})
        )
        x["time_local"] = pd.to_datetime(x["time_local"])
    return x


def load_system():
    now = datetime.now(timezone.utc)
    return fetch_elering_system(now - timedelta(hours=48), now + timedelta(hours=2))

@st.cache_data(ttl=900)
def load_baltic_system_snapshot():
    path = Path(__file__).resolve().parent / "data" / "baltic_system_snapshot.json"
    if not path.exists():
        return {}, {"ok": False, "error": "snapshot puudub"}
    try:
        import json
        return json.loads(path.read_text(encoding="utf-8")), {"ok": True, "error": None}
    except Exception as exc:
        return {}, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

def pct_delta(current, previous):
    try:
        c, p = float(current), float(previous)
        if pd.isna(c) or pd.isna(p) or p == 0: return None
        return (c - p) / abs(p) * 100.0
    except Exception:
        return None

def delta_text(current, previous):
    d = pct_delta(current, previous)
    return f"{d:+.1f}% vs 24h tagasi" if d is not None else None

def snapshot_region(data, region):
    return (data.get("regions", {}).get(region, {}) if isinstance(data, dict) else {}) or {}

def snapshot_history_df(data, region):
    rows = snapshot_region(data, region).get("history", [])
    if not rows: return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["time_utc"] = pd.to_datetime(df["time_utc"], utc=True, errors="coerce")
    df["time_local"] = df["time_utc"].dt.tz_convert(TALLINN)
    return df.dropna(subset=["time_utc"]).sort_values("time_utc")


def load_storage(key: str):
    return fetch_gas_storage(key)


def load_entsoe_generation(key: str, region: str = "EE"):
    now = datetime.now(timezone.utc)
    return fetch_entsoe_generation_by_type(key, now - timedelta(hours=36), now + timedelta(hours=1), region)


def load_entsoe_flows(key: str):
    now = datetime.now(timezone.utc)
    return fetch_entsoe_estonia_flows(key, now - timedelta(hours=36), now + timedelta(hours=1))

def load_entsoe_baltic_flows(key: str):
    now = datetime.now(timezone.utc)
    return fetch_entsoe_baltic_flows(key, now - timedelta(hours=36), now + timedelta(hours=1))


def load_entsoe_load(key: str, region: str = "EE"):
    now = datetime.now(timezone.utc)
    return fetch_entsoe_actual_load(key, now - timedelta(hours=36), now + timedelta(hours=1), region)


def load_ngp_current(area: str):
    return fetch_eex_ngp_current(area)


def load_brent():
    return fetch_eia_brent()


def load_eua():
    return fetch_eex_eua_auction()


@st.cache_data(ttl=900)
def load_eu_day_ahead_snapshot():
    path = Path(__file__).resolve().parent / "data" / "eu_day_ahead_prices.json"
    if not path.exists():
        return {}, {"ok": False, "error": "data/eu_day_ahead_prices.json puudub"}
    try:
        import json
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload, {"ok": True, "error": None}
    except Exception as exc:
        return {}, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}



EU_PRICE_LABEL_POINTS = {
    "AUT": (47.5, 14.3, "AT"),
    "BEL": (50.8, 4.7, "BE"),
    "BGR": (42.7, 25.5, "BG"),
    "HRV": (45.2, 16.2, "HR"),
    "CZE": (49.8, 15.5, "CZ"),
    "DEU": (51.1, 10.4, "DE"),
    "LUX": (49.6, 6.1, "LU"),
    "DNK": (56.1, 9.4, "DK"),
    "EST": (58.6, 25.2, "EE"),
    "ESP": (40.3, -3.7, "ES"),
    "FIN": (63.8, 26.0, "FI"),
    "FRA": (46.5, 2.4, "FR"),
    "GRC": (39.1, 22.0, "GR"),
    "HUN": (47.1, 19.3, "HU"),
    "LVA": (56.9, 24.6, "LV"),
    "LTU": (55.2, 23.9, "LT"),
    "NLD": (52.2, 5.5, "NL"),
    "POL": (52.0, 19.2, "PL"),
    "PRT": (39.7, -8.0, "PT"),
    "ROU": (45.8, 24.9, "RO"),
    "SVK": (48.7, 19.5, "SK"),
    "SVN": (46.1, 14.9, "SI"),
    "SWE": (62.0, 16.0, "SE"),
}

def _eu_map_df(payload: dict, date_str: str) -> pd.DataFrame:
    # A44 day-ahead prices belong to a delivery date. An hourly snapshot job
    # running late does not invalidate prices already published for that date.
    rows = []
    day = (payload.get("days", {}) or {}).get(date_str, {}) if isinstance(payload, dict) else {}
    for row in day.get("countries", []) or []:
        if row.get("price_eur_mwh") is None:
            continue
        rows.append(row)
    return pd.DataFrame(rows)



# v1: Price-based screening only, not a reconstruction of the SDAC order book.
# Price compatibility is explicitly distinguished from the marginal technology.
NP_PORTAL_ZONES = {
    "AT": "AT", "BE": "BE", "BG": "BG", "DE-LU": "GER",
    "DK1": "DK1", "DK2": "DK2", "EE": "EE", "FI": "FI", "FR": "FR",
    "LV": "LV", "LT": "LT", "NL": "NL", "PL": "PL", "RO": "TEL",
    "SI": "ELES", "SE1": "SE1", "SE2": "SE2", "SE3": "SE3", "SE4": "SE4", "NO4": "NO4",
}
NP_PRICE_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"

def _np_expected_intervals(date_str):
    # Nord Pool delivery day is CET/CEST, not the Tallinn calendar day.
    start = pd.Timestamp(date_str, tz="Europe/Stockholm")
    end = start + pd.DateOffset(days=1)
    return pd.date_range(start.tz_convert("UTC"), end.tz_convert("UTC"),
                         freq="15min", inclusive="left")


def _np_portal_series(payload, zones, date_str):
    """Accept only a complete 15-minute delivery day; never fill gaps."""
    expected = _np_expected_intervals(date_str)
    result = {}
    if not isinstance(payload, dict) or str(payload.get("currency", "")).upper() != "EUR":
        return result
    entries = payload.get("multiAreaEntries") or []
    if not isinstance(entries, list):
        return result
    rows = {zone: {} for zone in zones}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        start = pd.to_datetime(entry.get("deliveryStart"), utc=True, errors="coerce")
        end = pd.to_datetime(entry.get("deliveryEnd"), utc=True, errors="coerce")
        if pd.isna(start) or pd.isna(end) or end - start != pd.Timedelta(minutes=15) or start not in expected:
            continue
        values = entry.get("entryPerArea") or {}
        if not isinstance(values, dict):
            continue
        for zone in zones:
            value = pd.to_numeric(values.get(NP_PORTAL_ZONES[zone]), errors="coerce")
            if pd.notna(value) and -10000 < value < 10000:
                # Duplicate conflicting intervals invalidate the entire zone.
                old = rows[zone].get(start)
                rows[zone][start] = float(value) if old is None or old == value else float("nan")
    for zone, data in rows.items():
        series = pd.Series(data, dtype=float).reindex(expected)
        if series.notna().all():
            result[zone] = series
    return result


@st.cache_data(ttl=900, show_spinner=False)
def _load_np_screening_prices(date_str, zones):
    import requests
    wanted = [z for z in zones if z in NP_PORTAL_ZONES]
    result = {}
    if wanted:
        try:
            response = requests.get(NP_PRICE_URL, params={
                "date": date_str, "market": "DayAhead", "currency": "EUR",
                "deliveryArea": ",".join(NP_PORTAL_ZONES[z] for z in wanted),
            }, timeout=(4, 12))
            response.raise_for_status()
            result = _np_portal_series(response.json(), wanted, date_str)
        except (requests.RequestException, ValueError, TypeError):
            pass
    # Elering republishes Nord Pool results for these four zones. Its interval
    # data must pass the same CET-day completeness checks.
    missing = [z for z in ("EE", "LV", "LT", "FI") if z in wanted and z not in result]
    if missing:
        try:
            expected = _np_expected_intervals(date_str)
            data, status = fetch_elering_prices(expected[0].to_pydatetime(),
                (expected[-1] + pd.Timedelta(minutes=15)).to_pydatetime())
            if status.ok and not data.empty:
                for zone in missing:
                    rows = data.loc[data["region"] == zone, ["time_utc", "price"]].copy()
                    counts = rows.groupby("time_utc")["price"].nunique()
                    if (counts > 1).any():
                        continue
                    series = rows.drop_duplicates("time_utc").set_index("time_utc")["price"].reindex(expected)
                    if series.notna().all() and series.between(-10000, 10000).all():
                        result[zone] = series
        except Exception:
            pass
    return result


@st.cache_data(ttl=900, show_spinner=False)
def _load_gas_screening_inputs():
    # Fetch only on the Europe map route. Never carry a stale gas day forward.
    def get_gas(area):
        try:
            df, status = fetch_eex_ngp_current(area)
            return area, df if status.ok else pd.DataFrame()
        except Exception:
            return area, pd.DataFrame()
    with ThreadPoolExecutor(max_workers=4) as pool:
        gas = dict(pool.map(get_gas, ("TTF", "LVA-EST", "FIN", "LTU")))
    try:
        eua, status = fetch_eex_eua_auction()
        if not status.ok:
            eua = pd.DataFrame()
    except Exception:
        eua = pd.DataFrame()
    return gas, eua


def _gas_cost_range(zone, date_str, gas_frames, eua):
    # Regional NGP preferred; TTF is a proxy for other European markets.
    # Assumptions: CCGT fuel efficiency 45–60%, natural gas 0.202 tCO2/MWh
    # thermal, variable O&M 2–5 EUR/MWh; no start-up costs / opportunity cost.
    gas_area = {"EE": "LVA-EST", "LV": "LVA-EST", "LT": "LTU", "FI": "FIN"}.get(zone, "TTF")
    gas = gas_frames.get(gas_area, pd.DataFrame())
    if gas.empty or eua.empty:
        return None
    d = pd.Timestamp(date_str).date()
    vals = gas.loc[pd.to_datetime(gas["delivery_date"], errors="coerce").dt.date == d, "price_eur_mwh"]
    # EUA: latest primary auction not after the day-ahead auction date,
    # no older than seven calendar days. No future information.
    cutoff = pd.Timestamp(date_str) - pd.Timedelta(days=1)
    e = eua.copy()
    e["date"] = pd.to_datetime(e["date"], errors="coerce").dt.normalize()
    e = e.loc[e["date"].between(cutoff - pd.Timedelta(days=7), cutoff)].sort_values("date")
    if vals.empty or e.empty:
        return None
    g = float(vals.iloc[-1])
    c = float(e.iloc[-1]["price_eur_tco2"])
    if not 0 < g < 500 or not 0 < c < 500:
        return None
    return (g + 0.202*c)/0.60 + 2, (g + 0.202*c)/0.45 + 5



# ZEW-inspired pilot: independent quantity necessity screen and price-cost screen.
# Neither on its own identifies the actual auction order.
MARGINAL_PILOT_ZONES = {"EE":"10Y1001A1001A39I", "LV":"10YLV-1001A00074",
                        "LT":"10YLT-1001A0008Q", "FI":"10YFI-1--------U"}
MARGINAL_TARGETS = {"B04":"Gaas", "B07":"Põlevkivi"}
MARGINAL_RES = {"B16", "B18", "B19"}
MARGINAL_NEIGHBOURS = {"EE":("LV","FI"), "LV":("EE","LT"),
                       "LT":("LV","PL","SE4"), "FI":("EE","SE1","SE3","NO4")}
# Other technologies' installed MW are treated as a generous upper bound,
# not as available dispatch. This deliberately makes the necessity test hard.
# 10% extra on competitors covers some uncertainty in annual installed capacity.

def _marginal_xml_series(xml, grid=None, position_domain=None):
    """Parse ENTSO-E TimeSeries including A03 variable-block intervals.

    Conflicting duplicate data are rejected; no interpolation across periods.
    Preserve signed quantities for net positions. Reject unknown resolutions.
    """
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml)
    rows = {}
    seen = set()
    for ts in root.findall(".//{*}TimeSeries"):
        psr = ts.findtext(".//{*}psrType") or "total"
        sign=1
        if position_domain:
            in_d=ts.findtext("{*}in_Domain.mRID") or ts.findtext("{*}inBiddingZone_Domain.mRID")
            out_d=ts.findtext("{*}out_Domain.mRID") or ts.findtext("{*}outBiddingZone_Domain.mRID")
            if in_d==position_domain and out_d!=position_domain:
                sign=-1
            elif out_d==position_domain and in_d!=position_domain:
                sign=1
            elif not (in_d==out_d==position_domain):
                # Unknown direction. Do not infer the sign.
                continue
        # Generation consumption series are not output.
        if ts.find("{*}outBiddingZone_Domain.mRID") is not None and psr != "total":
            continue
        curve = ts.findtext("{*}curveType") or "A01"
        if curve not in ("A01", "A03"):
            continue
        for period in ts.findall("{*}Period"):
            start = pd.to_datetime(period.findtext("{*}timeInterval/{*}start"), utc=True, errors="coerce")
            end = pd.to_datetime(period.findtext("{*}timeInterval/{*}end"), utc=True, errors="coerce")
            if pd.isna(start) or pd.isna(end) or end <= start:
                continue
            resolution = period.findtext("{*}resolution")
            if resolution == "P1Y" and grid is None:
                step = end-start
            else:
                step = {"PT15M":pd.Timedelta(minutes=15), "PT30M":pd.Timedelta(minutes=30),
                        "PT60M":pd.Timedelta(hours=1),"PT1H":pd.Timedelta(hours=1),
                        "P1D":pd.Timedelta(days=1)}.get(resolution)
            if step is None:
                continue
            points = []
            for p in period.findall("{*}Point"):
                try:
                    pos = int(p.findtext("{*}position"))
                    value = float(p.findtext("{*}quantity") or p.findtext("{*}price.amount"))
                    if pos > 0 and pd.notna(value) and abs(value)<1000000:
                        points.append((pos, sign*abs(value) if position_domain and in_d!=out_d else value))
                except (TypeError, ValueError):
                    continue
            points.sort()
            for i,(pos,value) in enumerate(points):
                t = start+(pos-1)*step
                next_t = (start+(points[i+1][0]-1)*step) if i+1<len(points) else end
                stop = min(end, next_t if curve=="A03" else t+step)
                if t>=stop:
                    continue
                times = [t] if grid is None else grid[grid.searchsorted(t):grid.searchsorted(stop)]
                for key in times:
                    k = (psr,key)
                    if k in seen and rows.get(k)!=value:
                        rows[k]=float("nan")
                    else:
                        rows[k]=value
                    seen.add(k)
    result = {}
    for (psr,t),value in rows.items():
        result.setdefault(psr,{})[t]=value
    return {psr: pd.Series(data,dtype=float).sort_index() if grid is None
            else pd.Series(data,dtype=float).reindex(grid) for psr,data in result.items()}


def _marginal_entsoe_request(token, params, start, end, grid=None):
    import requests
    try:
        r = requests.get("https://web-api.tp.entsoe.eu/api", params={
            **params, "securityToken":token,
            "periodStart":start.strftime("%Y%m%d%H%M"),
            "periodEnd":end.strftime("%Y%m%d%H%M")}, timeout=(4,15))
        if r.status_code != 200:
            return {}
        return _marginal_xml_series(r.text,grid,params.get("in_Domain") if params.get("businessType")=="B09" else None)
    except Exception:
        # Never include the API token or request URL in user-facing diagnostics.
        return {}


@st.cache_data(ttl=21600, show_spinner=False)
def _load_marginal_capacity_history(_token, zone, date_str):
    domain=MARGINAL_PILOT_ZONES[zone]
    start=_np_expected_intervals(date_str)[0]
    # Use history preceding the day-ahead auction; no observations from
    # delivery day or auction day (which may not yet be complete).
    hist_end=start-pd.Timedelta(days=1)
    hist_start=hist_end-pd.Timedelta(days=14)
    grid=pd.date_range(hist_start,hist_end,freq="15min",inclusive="left")
    ys=pd.Timestamp(year=pd.Timestamp(date_str).year,month=1,day=1,
                    tz="Europe/Stockholm").tz_convert("UTC")
    ye=(ys.tz_convert("Europe/Stockholm")+pd.DateOffset(years=1)).tz_convert("UTC")
    with ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(_marginal_entsoe_request,_token,{"documentType":"A68","processType":"A33",
                      "in_Domain":domain},ys,ye)
        h=pool.submit(_marginal_entsoe_request,_token,{"documentType":"A75","processType":"A16",
                      "in_Domain":domain},hist_start,hist_end,grid)
        raw_caps,hist=a.result(),h.result()
    return _marginal_build_capacity_profiles(raw_caps,hist,grid)


def _marginal_build_capacity_profiles(raw_caps,hist,grid):
    caps={}
    for psr,s in raw_caps.items():
        if psr.startswith("B") and len(s) and s.notna().all() and s.nunique()==1 and s.iloc[0]>=0:
            caps[psr]=float(s.iloc[0])
    if any(psr.startswith("B") and psr not in caps for psr in raw_caps):
        caps={}  # incomplete/conflicting installed capacity must not imply zero
    # Nominal capacity series must include all actually observed material
    # non-storage/renewable production types; missing values invalidate the bound.
    for psr,series in hist.items():
        if psr.startswith("B") and series.notna().any() and series.max()>caps.get(psr,0)*1.10+25:
            caps={}
            break
    profiles={}
    for psr in MARGINAL_TARGETS:
        series=hist.get(psr,pd.Series(dtype=float))
        if not (len(series)==len(grid) and series.notna().mean()>=0.95 and series.dropna().ge(0).all()):
            continue
        # Observed output of all other dispatchable technologies, per hour
        # of day in the delivery timezone; use the combined output rather
        # than summing individual quantiles. Missing material types invalidate
        # the historical profile rather than assuming zero.
        competitors=[k for k,v in caps.items() if k not in MARGINAL_RES and k!=psr and v>0]
        if any(k not in hist for k in competitors):
            continue
        other=pd.Series(0.0,index=grid)
        for k in competitors:
            other=other+hist[k].reindex(grid).where(hist[k].reindex(grid).ge(0))
        if other.notna().mean()<.95:
            continue
        hour=other.index.tz_convert("Europe/Stockholm").hour
        groups=other.groupby(hour)
        bounds=groups.agg(low=lambda x:x.quantile(.10), high=lambda x:x.quantile(.90), count="count")
        if len(bounds)!=24 or (bounds["count"]<40).any():
            continue
        # Recently demonstrated output is NOT guaranteed available capacity.
        profiles[psr]={"peak":float(series.quantile(.95)), "low":bounds["low"].to_dict(),
                       "high":bounds["high"].to_dict()}
    return caps,profiles


@st.cache_data(ttl=3600, show_spinner=False)
def _load_marginal_day(_token, zone, date_str):
    domain=MARGINAL_PILOT_ZONES[zone]
    grid=_np_expected_intervals(date_str)
    start=grid[0]
    end=grid[-1]+pd.Timedelta(minutes=15)
    jobs={
        "load":{"documentType":"A65","processType":"A01","outBiddingZone_Domain":domain},
        "generation":{"documentType":"A71","processType":"A01","in_Domain":domain},
        "renewables":{"documentType":"A69","processType":"A01","in_Domain":domain},
        "position":{"documentType":"A25","businessType":"B09","Contract_MarketAgreement.Type":"A01",
                    "in_Domain":domain,"out_Domain":domain},
    }
    # Keep concurrency bounded at 4 per zone; cache on the map only.
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures={k:pool.submit(_marginal_entsoe_request,_token,p,start,end,grid) for k,p in jobs.items()}
        return {k:f.result() for k,f in futures.items()}


def _marginal_eua_value(eua,date_str):
    if eua.empty:
        return None
    d=pd.Timestamp(date_str)-pd.Timedelta(days=1)
    dates=pd.to_datetime(eua["date"],errors="coerce").dt.normalize()
    e=eua.loc[dates.between(d-pd.Timedelta(days=7),d)].assign(_date=dates).sort_values("_date")
    if e.empty:
        return None
    c=float(e.iloc[-1]["price_eur_tco2"])
    return c if 0<c<500 else None


def _marginal_cost_bands(zone,date_str,gas,eua):
    bands={}
    b=_gas_cost_range(zone,date_str,gas,eua)
    if b:
        bands["B04"]=b
    # Screening scenario, not an actual plant offer. ERR (March 2025) reported
    # Auvere non-CO2 cost EUR 30–40/MWh; Moody's April 2026 reports older Narva
    # units at 1.0–1.3 t/MWh. Lower emission scenario allows mixed fuel/Auvere.
    c=_marginal_eua_value(eua,date_str)
    if zone=="EE" and c is not None:
        bands["B07"]=(30+0.7*c,40+1.3*c)
    return bands


def _marginal_physical_frame(day,caps,grid):
    """Quantity test using local scheduled generation and renewables.

    Cross-check separately with forecast demand + positive export net position.
    Missing PV / wind forecasts cannot be silently assumed zero when capacity exists.
    """
    def total(k):
        return day.get(k,{}).get("total",pd.Series(index=grid,dtype=float)).reindex(grid)
    load=total("load")
    generation=total("generation")
    position=total("position")
    res=pd.Series(0.0,index=grid)
    if not caps:
        return pd.DataFrame(index=grid)
    for psr in MARGINAL_RES:
        if psr in day.get("renewables",{}):
            s=day["renewables"][psr].reindex(grid)
            res=res+s.where(s.ge(0))
        elif caps.get(psr,0)>0:
            res[:]=float("nan")
    # Total generation forecast and net market position differ in coverage;
    # reject material mismatch instead of filling missing data from one source.
    tolerance=(load.abs()*0.10).clip(lower=75)
    valid=(load.gt(0)&generation.ge(0)&res.ge(0)&
           (generation-(load+position)).abs().le(tolerance)&
           generation.ge(res-10)&position.notna())
    return pd.DataFrame({"load":load,"gen":generation,"net_export":position,
                         "res":res,"residual":(generation-res).clip(lower=0),"valid":valid})


def _marginal_dual_zone(zone,date_str,prices,day,caps,profiles,gas,eua,all_prices,diagnostics=None):
    grid=_np_expected_intervals(date_str)
    frame=_marginal_physical_frame(day,caps,grid)
    if diagnostics is not None:
        diagnostics["valid"]=frame.get("valid",pd.Series(False,index=grid))
        diagnostics["frame"]=frame
        diagnostics["targets"]={}
    if "valid" not in frame or not frame["valid"].any():
        return {"tech":"Määramata", "quantity":"Puuduv/lahknev DA info", "coverage":"0%"}
    bands=_marginal_cost_bands(zone,date_str,gas,eua)
    targets=[p for p in MARGINAL_TARGETS if caps.get(p,0)>0]
    if not targets:
        return {"tech":"Määramata","quantity":"Gaas/põlevkivi puudub","coverage":"0%"}
    known=all(p in bands and p in profiles for p in targets)
    hits={p:0 for p in targets}
    price_counts={p:int(prices.between(*bands[p]).sum()) for p in targets if p in bands}
    qty={p:0 for p in targets}
    necessity={p:0 for p in targets}
    # Require local evidence, without assuming that same-price neighbours are
    # price setters. Where prices converge the origin is unresolved.
    coupled=pd.Series(False,index=grid)
    missing_neighbour=False
    for other in MARGINAL_NEIGHBOURS[zone]:
        s=all_prices.get(other)
        if s is None:
            missing_neighbour=True
        else:
            neighbour=s.reindex(grid)
            if neighbour.isna().any():
                missing_neighbour=True
            coupled |= prices.sub(neighbour).abs().le(.01)
    imported=frame["net_export"].lt(-50)
    # Treat potential coupling/import as ambiguous, do not label it as a fuel.
    local=frame["valid"] & ~coupled & ~imported
    if missing_neighbour:
        # Missing neighbour prices: not adequate evidence to identify origin.
        local &= False
    if diagnostics is not None:
        diagnostics["local"]=local
        diagnostics["known"]=known
    for p in targets:
        # Independent quantity necessary: even under an optimistic upper bound
        # on every OTHER dispatchable domestic source, some of the target is
        # needed. And its residual could be met by recently demonstrated output.
        # This is a conservative adaptation of the ZEW residual-load screen,
        # not a full merit-order optimization; no outage assumption is invented.
        other=sum(v for k,v in caps.items() if k not in MARGINAL_RES and k!=p)
        other_upper=other*1.10+25
        required=frame["residual"]-other_upper
        profile=profiles.get(p)
        if profile is None:
            continue
        peak=min(caps[p],profile["peak"])
        hard=frame["valid"] & required.gt(0) & required.le(peak)
        necessity[p]=int(hard.sum())
        # Historical competing generation conditional on hour of day.
        # If both low- and high-output scenarios require the target, and
        # it could meet that remainder at recently observed output, quantity
        # evidence is robust to this historical band. Not physical necessity.
        hours=pd.Series(grid.tz_convert("Europe/Stockholm").hour,index=grid)
        other_low=hours.map(profile["low"])
        other_high=hours.map(profile["high"])
        residual_min=frame["residual"]-other_high
        residual_max=frame["residual"]-other_low
        q=frame["valid"] & residual_min.gt(0) & residual_max.le(peak)
        q |= hard
        qty[p]=int(q.sum())
        price_match=prices.between(*bands[p]) if p in bands else pd.Series(False,index=grid)
        matched=pd.Series(False,index=grid)
        if known:
            other_match=pd.Series(False,index=grid)
            for p2 in targets:
                if p2!=p:
                    other_match |= prices.between(*bands[p2])
            matched=q & price_match & ~other_match & local
            hits[p]=int(matched.sum())
        if diagnostics is not None:
            diagnostics["targets"][p]={"quantity":q,"cost":price_match,"matched":matched,
                                        "hard":hard,"min_mw":residual_min,"max_mw":residual_max}
    n=len(grid)
    def display(counts):
        return " / ".join(f"{MARGINAL_TARGETS[p]} {count}/{n}" for p,count in counts.items() if count)
    return {
        "tech":display(hits) or "Määramata",
        "cost":display(price_counts) or ("Vaste puudub" if known else "Kuluandmed puuduvad"),
        "quantity":(display(qty) or "Mudeli vaste puudub") if known else
                   ((display(qty)+"; ") if display(qty) else "")+"Kulu/ajaloo lünk",
        "necessary":display(necessity) or "—",
        "coverage":f"{int(frame['valid'].sum())}/{n} · kohalik {int(local.sum())}/{n}",
    }


def _eu_marginal_screening(df,date_str):
    """Use scheduled European response diagnostics; no live API fan-out."""
    import json
    from collections import Counter
    try:
        report=json.loads((Path(__file__).resolve().parent/"data/marginal_response.json").read_text(encoding="utf-8"))
        day=report.get("days",{}).get(date_str,{}) if report.get("model") in ("response-v3","response-v4","response-v5") else {}
    except (OSError,ValueError):
        day={}
    result={}
    for _,row in df.iterrows():
        zones=[x.strip() for x in str(row["zones"]).split(",")]
        raw=[day[z] for z in zones if z in day]
        if not raw:
            result[row["iso3"]]={"tech":"Ootab arvutust","evidence":"Hinna/tootmisandmed pole veel töödeldud","coverage":"—"}
            continue
        prices=[v["price_mean"] for v in raw if v.get("price_periods")==v.get("periods")]
        if len(prices)==len(zones) and abs(sum(prices)/len(prices)-float(row["price_eur_mwh"]))>1:
            result[row["iso3"]]={"tech":"Hinnakate/lahknevus","evidence":"Hinnatabel ja mudel ei ühti täielikult","coverage":"—"}
            continue
        counts=Counter(); alternatives=Counter(); evidence=Counter()
        total=len(zones)*len(_np_expected_intervals(date_str));covered=linked=0
        umm_applied=sum(v.get("umm",{}).get("applied_periods",0) for v in raw)
        umm_unresolved=sum(v.get("umm",{}).get("unresolved_periods",0) for v in raw)
        umm_complete=report.get("umm",{}).get(date_str,{}).get("complete",False)
        for v in raw:
            counts.update(v["candidates"]); alternatives.update(v["alternatives"])
            evidence.update(v["evidence"])
            covered+=v["candidate_periods"];linked+=v["coupled_periods"]
        if len(raw)<len(zones):evidence["töötlemata tsooni-perioodid"]+=(len(zones)-len(raw))*len(_np_expected_intervals(date_str))
        def pct(n):
            return f"{100*n/total:.1f}%".replace(".",",") if total else "—"
        top=" · ".join(f"{k} {pct(n)}" for k,n in counts.most_common(3))
        alts=" · ".join(f"{k} {pct(n)}" for k,n in alternatives.most_common(2))
        if alts:top=(top+" · " if top else "")+"Konkureerivad: "+alts
        result[row["iso3"]]={"tech":top or ("Mittepositiivne hind" if evidence.get("mittepositiivne hind")==total else "Tõendeid vähe"),
           "evidence":" · ".join(f"{k} {pct(v)}" for k,v in evidence.most_common() if v),
           "coverage":f"{pct(covered)} · seotud hind {pct(linked)}"+(f" · UMM arvestatud {pct(umm_applied)}; lahendamata {pct(umm_unresolved)}" if umm_complete else " · UMM kontrollimata")}
    return result


def _render_eu_price_map(df: pd.DataFrame, title: str, marginal_screening=None):
    if df.empty:
        st.info(f"{title}: andmed pole snapshot'is saadaval.")
        return

    x = df.copy()
    x["price_eur_mwh"] = pd.to_numeric(x["price_eur_mwh"], errors="coerce")
    x = x.dropna(subset=["iso3", "price_eur_mwh"])
    if x.empty:
        st.info(f"{title}: valideeritud hinnad puuduvad.")
        return

    # Base choropleth keeps the colour comparison.
    fig = px.choropleth(
        x,
        locations="iso3",
        color="price_eur_mwh",
        hover_name="country",
        hover_data={
            "iso3": False,
            "price_eur_mwh": ":.2f",
            "zones": True,
        },
        labels={
            "price_eur_mwh": "€/MWh",
            "zones": "Hinnapiirkonnad",
        },
        scope="europe",
        title=title,
        color_continuous_scale="YlOrRd",
    )

    # Numeric labels are a separate Scattergeo layer because choropleth itself
    # only shows numeric values in hover, not persistently on the map.
    label_rows = []
    for _, row in x.iterrows():
        point = EU_PRICE_LABEL_POINTS.get(str(row["iso3"]))
        if point is None:
            continue
        lat, lon, code = point
        label_rows.append({
            "lat": lat,
            "lon": lon,
            "code": code,
            "price": float(row["price_eur_mwh"]),
            "country": row.get("country", code),
        })

    if label_rows:
        labels_df = pd.DataFrame(label_rows)
        fig.add_trace(
            go.Scattergeo(
                lon=labels_df["lon"],
                lat=labels_df["lat"],
                mode="markers+text",
                marker={
                    "size": 31,
                    "color": "rgba(255,255,255,0.90)",
                    "line": {"width": 1, "color": "rgba(30,30,30,0.70)"},
                },
                text=[
                    f"<b>{code}</b><br>{price:.1f}"
                    for code, price in zip(labels_df["code"], labels_df["price"])
                ],
                textposition="middle center",
                textfont={"size": 9, "color": "#111111"},
                customdata=labels_df[["country", "price"]],
                hovertemplate=(
                    "<b>%{customdata[0]}</b><br>"
                    "%{customdata[1]:.2f} €/MWh"
                    "<extra></extra>"
                ),
                showlegend=False,
            )
        )

    fig.update_geos(
        showcountries=True,
        countrycolor="rgba(255,255,255,0.75)",
        showcoastlines=True,
        coastlinecolor="rgba(90,90,90,0.45)",
        showocean=True,
        oceancolor="rgba(230,238,247,0.65)",
        fitbounds="locations",
        visible=False,
    )
    fig.update_layout(
        margin={"r": 0, "t": 48, "l": 0, "b": 0},
        coloraxis_colorbar_title="€/MWh",
        height=620,
    )
    st.plotly_chart(fig, use_container_width=True)
    source_links(("entsoe_api", "A44 day-ahead"), ("dayahead_snapshot", "GitHub Actions snapshot"))
    st.caption(
        "Kaardil olev number = päeva-ette keskmine hind €/MWh. "
        "Mitme hinnapiirkonnaga riigi puhul on kuvatud snapshot'is arvutatud "
        "piirkondade aritmeetiline keskmine."
    )

    x = x.drop_duplicates("iso3").copy()
    x["price_eur_mwh"] = x["price_eur_mwh"].round(2)
    x["Koht"] = x["price_eur_mwh"].rank(method="min").astype(int)
    ranking = x.sort_values(["Koht", "country"]).reset_index(drop=True)
    ee = ranking[ranking["iso3"] == "EST"]
    st.markdown(f"#### Riikide hinnavõrdlus · {title}")
    if not ee.empty:
        row = ee.iloc[0]
        st.info(f"🇪🇪 Eesti on soodsuselt **{row['Koht']}. kohal** {len(ranking)} riigi seas · **{row['price_eur_mwh']:.2f} €/MWh**")
    else:
        st.caption("Eesti hind puudub, kohta ei saa määrata.")
    table = ranking[["Koht", "country", "price_eur_mwh"]].copy()
    table.columns = ["Koht", "Riik", "Hind €/MWh"]
    if marginal_screening is not None:
        for key, label in (("tech","Hinnakujunemise kandidaadid (%)"),
                           ("evidence","Tõendi liik (%)"),
                           ("coverage","Kandidaadiga (%) · seotud hind (%)")):
            table[label] = ranking["iso3"].map(lambda iso: marginal_screening.get(iso,{}).get(key,"—"))
    style = table.style.format({"Hind €/MWh": "{:.2f}"})
    if not ee.empty:
        style = style.set_properties(subset=pd.IndexSlice[ee.index.tolist(), :], **{"background-color": "#cfeaff", "color": "#102c48"})
    st.dataframe(style, hide_index=True, use_container_width=True, height=35 * (len(table) + 1) + 4)
    st.caption("Võrdluses on avaldatud hinnaga riigid. Sama sendihinnaga riigid jagavad kohta.")


def _shade_month_groups(df: pd.DataFrame):
    """Same subtle background for all EE/LV/LT/FI rows belonging to one month."""
    months = list(dict.fromkeys(df["Kuu"].astype(str).tolist()))
    parity = {m: i % 2 for i, m in enumerate(months)}
    def row_style(row):
        bg = "background-color: rgba(120, 120, 120, 0.08)" if parity.get(str(row["Kuu"]), 0) else "background-color: rgba(120, 120, 120, 0.02)"
        return [bg] * len(row)
    return df.style.apply(row_style, axis=1).format({
        "Keskmine €/MWh": "{:.2f}", "Aasta algusest €/MWh": lambda v: f"{v:.2f}" if pd.notna(v) else "—", "Min €/MWh": "{:.2f}", "Max €/MWh": "{:.2f}",
        "Min aeg": lambda x: x.strftime("%d.%m.%Y %H:%M") if pd.notna(x) else "",
        "Max aeg": lambda x: x.strftime("%d.%m.%Y %H:%M") if pd.notna(x) else "",
    })


@st.cache_data(ttl=900)
def load_futures_snapshot():
    path = Path(__file__).resolve().parent / "data" / "futures.json"
    if not path.exists():
        return {}, {"ok": False, "error": "data/futures.json puudub"}
    try:
        import json
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload, {"ok": True, "error": None}
    except Exception as exc:
        return {}, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _future_key_rows(payload: dict, section: str):
    rows, _state = _future_rows_market_aware(payload, section, "key")
    if section == "power":
        # Existing snapshots may still label the current month as M+1.
        # Derive the displayed next periods from the validated forward curve.
        curve, _ = _future_rows_market_aware(payload, section, "curve")
        if not curve.empty:
            today = datetime.now(TALLINN).date()
            starts = {
                "month": f"{today.year}-{today.month:02d}-01",
                "quarter": f"{today.year}-{((today.month - 1) // 3) * 3 + 1:02d}-01",
                "year": f"{today.year}-01-01",
            }
            selected = []
            for series in ("Nordic SYS", "FI implied", "LT implied"):
                for horizon, tenor in (("M+1", "month"), ("Q+1", "quarter"), ("Y+1", "year")):
                    candidates = curve[(curve["series"] == series) & (curve["tenor"] == tenor) &
                                       (curve["delivery_start"] > starts[tenor])].sort_values("delivery_start")
                    if not candidates.empty:
                        item = candidates.iloc[0]
                        selected.append({"series": series, "horizon": horizon,
                                         "delivery": item["delivery"], "settlement": item["settlement"],
                                         "open_interest": item.get("open_interest"),
                                         "source_product": item["source_product"]})
            return pd.DataFrame(selected) if selected else rows
    return rows


def _future_curve_rows(payload: dict, section: str):
    rows, _state = _future_rows_market_aware(payload, section, "curve")
    return rows





def _futures_diag(payload: dict, section: str) -> tuple[str, list[str]]:
    if not isinstance(payload, dict) or not payload:
        return "snapshot puudub", []
    updated = pd.to_datetime(payload.get("updated_at"), utc=True, errors="coerce")
    updated_txt = "uuendamata"
    if pd.notna(updated):
        try:
            updated_txt = updated.tz_convert(TALLINN).strftime("%d.%m.%Y %H:%M")
        except Exception:
            updated_txt = str(updated)
    errors = payload.get(section, {}).get("errors", []) if isinstance(payload.get(section, {}), dict) else []
    return updated_txt, list(errors or [])



SOURCE_LINKS = {
    "elering_prices": ("Elering NPS / Nord Pool day-ahead API", "https://dashboard.elering.ee/api/nps/price"),
    "elering_system": ("Elering electricity system API", "https://dashboard.elering.ee/api/system/with-plan"),
    "entsoe_tp": ("ENTSO-E Transparency Platform", "https://transparency.entsoe.eu/"),
    "entsoe_api": ("ENTSO-E Web API", "https://web-api.tp.entsoe.eu/api"),
    "eex_ngp": ("EEX Neutral Gas Price", "https://gasandregistry.eex.com/Gas/NGP/"),
    "eex_eua": ("EEX EU ETS primary market auction", "https://www.eex.com/en/market-data/environmentals/spot"),
    "eia_brent": ("U.S. EIA Europe Brent Spot Price FOB", "https://www.eia.gov/dnav/pet/hist/RBRTED.htm"),
    "gie_agsi": ("GIE AGSI+ gas storage", "https://agsi.gie.eu/"),
    "ice_ttf": ("ICE Endex Dutch TTF Natural Gas Futures", "https://www.ice.com/products/27996665/Dutch-TTF-Natural-Gas-Futures/data"),
    "ice_brent": ("ICE Futures Europe Brent Crude Futures", "https://www.ice.com/products/219/Brent-Crude-Futures/data"),
    "euronext_power": ("Euronext Nord Pool Power Futures", "https://live.euronext.com/en/products/commodities/power-derivatives"),
    "baltic_snapshot": ("BalticPulse Baltic system snapshot", "data/baltic_system_snapshot.json"),
    "futures_snapshot": ("BalticPulse futures snapshot", "data/futures.json"),
    "dayahead_snapshot": ("BalticPulse EU day-ahead snapshot", "data/eu_day_ahead_prices.json"),
}

def source_link(key: str, note: str | None = None):
    label, url = SOURCE_LINKS[key]
    suffix = f" — {note}" if note else ""
    if url.startswith("data/"):
        st.caption(f"Allikas: **{label}** (`{url}`){suffix}")
    else:
        st.markdown(f"Allikas: [{label}]({url}){suffix}")


def source_links(*items):
    parts = []
    for item in items:
        key = item[0]
        note = item[1] if len(item) > 1 else None
        label, url = SOURCE_LINKS[key]
        if url.startswith("data/"):
            part = f"**{label}** (`{url}`)"
        else:
            part = f"[{label}]({url})"
        if note:
            part += f" — {note}"
        parts.append(part)
    st.markdown("Allikad: " + " · ".join(parts))



def _is_weekend_market_closed(tz_name: str, now_utc=None) -> bool:
    now_utc = now_utc or datetime.now(timezone.utc)
    try:
        local_now = now_utc.astimezone(ZoneInfo(tz_name))
    except Exception:
        local_now = now_utc
    return local_now.weekday() >= 5


def _futures_market_state(section: str, payload: dict, now_utc=None) -> dict:
    meta = (payload or {}).get(section, {}) if isinstance(payload, dict) else {}
    tz_name = meta.get("timezone") or {
        "power": "Europe/Paris",
        "gas": "Europe/Amsterdam",
        "brent": "Europe/London",
    }.get(section, "UTC")

    observed = pd.to_datetime(meta.get("observed_at"), utc=True, errors="coerce")
    if pd.isna(observed) and not meta.get("fallback"):
        observed = pd.to_datetime((payload or {}).get("updated_at"), utc=True, errors="coerce")

    now = pd.Timestamp(now_utc or datetime.now(timezone.utc))
    if now.tzinfo is None:
        now = now.tz_localize("UTC")
    age_hours = (now.tz_convert("UTC") - observed).total_seconds() / 3600 if pd.notna(observed) else None

    return {
        "closed": _is_weekend_market_closed(tz_name, now_utc=now_utc),
        "timezone": tz_name,
        "observed_at": observed,
        "age_hours": age_hours,
        "fallback": bool(meta.get("fallback")),
    }


def _future_rows_market_aware(payload: dict, section: str, kind: str):
    state = _futures_market_state(section, payload)
    rows = ((payload or {}).get(section, {}) or {}).get(kind, []) if isinstance(payload, dict) else []
    if not rows:
        return pd.DataFrame(), state

    # Retain the last known exchange data even during market closures or API
    # failures. The observation timestamp and warning remain visible above it.
    return pd.DataFrame(rows), state


def _render_futures_market_state(state: dict):
    observed = state.get("observed_at")
    observed_txt = "aeg teadmata"
    if pd.notna(observed):
        observed_txt = observed.tz_convert(TALLINN).strftime("%d.%m.%Y %H:%M")

    if state.get("closed"):
        st.info(
            f"🔒 TURG SULETUD — kuvatakse viimane kättesaadav börsiinfo, kogutud **{observed_txt}**."
        )
    elif state.get("age_hours") is None:
        st.warning("Viimase kättesaadava futuurihinna kogumise aeg on teadmata; uut hinda ei ole kinnitatud.")
    elif state["age_hours"] > 36 or state.get("fallback"):
        st.warning(f"Värsket futuuriinfot ei ole saadud. Kuvatakse viimane kättesaadav hind, kogutud **{observed_txt}**.")
    else:
        st.caption(f"Börsiandmed viimati kogutud: {observed_txt} (viitega turuandmed).")


def load_comparison_capacity(region, year, _token, from_region):
    """Load year-ahead directional transfer capacity; never a demand record."""
    start = pd.Timestamp(year=year, month=1, day=1, tz="Europe/Brussels").tz_convert("UTC")
    end = pd.Timestamp(year=year+1, month=1, day=1, tz="Europe/Brussels").tz_convert("UTC")
    params = {"periodStart": start.strftime("%Y%m%d%H%M"), "periodEnd": end.strftime("%Y%m%d%H%M")}
    params.update({"documentType": "A61", "contract_MarketAgreement.Type": "A04",
                   "out_Domain": _energy_sources.ENTSOE_DOMAINS[from_region],
                   "in_Domain": _energy_sources.ENTSOE_DOMAINS[region]})
    xml, _ = _energy_sources._entsoe_get_xml(_token, params, retries=1)
    if not xml:
        return None
    frame = _energy_sources._parse_entsoe_timeseries(xml, value_name="reference_mw")
    if frame.empty:
        return None
    values = pd.to_numeric(frame.loc[(frame.time_utc >= start) & (frame.time_utc < end), "reference_mw"], errors="coerce")
    values = values[values >= 0]
    return float(values.max()) if not values.empty else None


# Source records reviewed on 2026-11-06; not automatically re-verified on page load.
DEMAND_RECORDS = {
    "EE": {
        "mw": 1723, "date": "05.02.2026", "time": "10.25",
        "source": "Elering",
        "url": "https://www.elering.ee/elektri-tarbimine-ja-tootmine",
        "note": "Eleringi avaldatud kõigi aegade tarbimisrekord; sisaldab hajatootmist.",
        "checked": "06.11.2026",
    },
    "LT": {
        "mw": 3153, "date": "18.04.1989", "time": None,
        "source": "ENTSO-E, 2014, lk 45",
        "url": "https://eepublicdownloads.entsoe.eu/clean-documents/Publications/Statistics/YSAR/entsoe_ys_ar_2014_web.pdf#page=45",
        "label": "Ajalooline hetketipp",
        "note": "ENTSO-E 2014. aasta aruandes avaldatud ajalooline hetketipp: 3153 MW, 18.04.1989. "
                "Litgrid avaldas 02.02.2026 kohta 15 minuti keskmise tarbimise rekordi 2648 MW. "
                "Mõõtmisperiood ja ajalooline ulatus erinevad; neid rekordeid ei saa samastada. "
                "Arhiiviväärtus ei ole jooksvalt kontrollitud kõigi aegade maksimum.",
        "checked": "06.11.2026",
    },
    "LV": {
        "mw": 1997, "date": "21.12.1988", "time": None,
        "source": "ENTSO-E, 2014, lk 45",
        "url": "https://eepublicdownloads.entsoe.eu/clean-documents/Publications/Statistics/YSAR/entsoe_ys_ar_2014_web.pdf#page=45",
        "label": "Ajalooline hetketipp",
        "note": "ENTSO-E 2014. aasta aruande ajalooliste hetketippude tabel: 1997 MW, 21.12.1988. "
                "IAEA 2007. aasta Balti energiauuring (lk 48) nimetab 1980. aastate lõpu tipuks 2059 MW, "
                "kuid ei anna täpset kuupäeva. Arvude erinevuse põhjus on kinnitamata. "
                "Sulgudes on dateeritud ENTSO-E arhiiviväärtus, mitte vaidlusteta kinnitatud kõigi aegade maksimum.",
        "checked": "06.11.2026",
    },
    "FI": {
        "mw": 15553, "date": "08.01.2026", "time": "17.00–17.15",
        "source": "Fingrid",
        "url": "https://www.fingrid.fi/sahkomarkkinainformaatio/kulutus-ja-tuotanto/",
        "note": "Fingridi avaldatud tarbimisrekord, 15 minuti keskmine võimsus. "
                "Tarbimine = tootmine + import − eksport.",
        "checked": "06.11.2026",
    },
}


def demand_record_display(value, region):
    """Return current MW and a dated, explicitly sourced historical record."""
    record = DEMAND_RECORDS.get(region, {})
    actual = f"{value:.0f} MW" if value is not None else "— MW"
    if record.get("mw") is None or not record.get("date"):
        return f"{actual} (rekord kinnitamata)", "Tarbimisrekord ja kuupäev: kinnitamata."
    caption = f"{record.get('label', 'Tarbimisrekord')}: {record['date']}"
    if record.get("time"):
        caption += f" kell {record['time']} (kohalik aeg)"
    caption += f" · [{record['source']}]({record['url']}) · kontrollitud {record['checked']}"
    return f"{actual} ({record['mw']:.0f} MW)", caption


def mw_with_reference(value, reference):
    actual = f"{value:.0f}" if value is not None else "—"
    maximum = f"{reference:.0f}" if reference is not None else "—"
    return f"{actual} MW ({maximum} MW)"


def parse_installed_capacity(xml_text, reference):
    """Read installed net capacity at the annual reporting date (ENTSO-E A68)."""
    import math
    import xml.etree.ElementTree as ET

    values = {}
    root = ET.fromstring(xml_text)
    for series in root.findall(".//{*}TimeSeries"):
        code = series.findtext(".//{*}psrType")
        if code not in ("B16", "B18", "B19"):
            continue
        unit = series.findtext("{*}quantity_Measure_Unit.name")
        if unit not in (None, "MAW"):
            continue
        for period in series.findall("{*}Period"):
            start = pd.to_datetime(period.findtext("{*}timeInterval/{*}start"), utc=True, errors="coerce")
            end = pd.to_datetime(period.findtext("{*}timeInterval/{*}end"), utc=True, errors="coerce")
            if pd.isna(start) or pd.isna(end) or not start <= reference < end:
                continue
            for point in period.findall("{*}Point"):
                quantity = pd.to_numeric(point.findtext("{*}quantity"), errors="coerce")
                if point.findtext("{*}position") == "1" and math.isfinite(quantity) and quantity >= 0:
                    values.setdefault(code, set()).add(float(quantity))
    # Conflicting series must not be added together or silently selected.
    wind = [next(iter(values[c])) for c in ("B18", "B19") if c in values and len(values[c]) == 1]
    conflict = any(len(values.get(c, set())) > 1 for c in ("B18", "B19"))
    return {
        "Tuul": sum(wind) if wind and not conflict else None,
        "Päike": next(iter(values["B16"])) if len(values.get("B16", set())) == 1 else None,
    }


def load_installed_capacity(region, year, _token):
    import xml.etree.ElementTree as ET

    start = pd.Timestamp(year=year, month=1, day=1, tz="Europe/Brussels").tz_convert("UTC")
    xml, status = _energy_sources._entsoe_get_xml(_token, {
        "documentType": "A68", "processType": "A33",
        "in_Domain": _energy_sources.ENTSOE_DOMAINS[region],
        "periodStart": start.strftime("%Y%m%d%H%M"),
        "periodEnd": (start + pd.Timedelta(days=1)).strftime("%Y%m%d%H%M"),
    }, retries=1)
    if not xml:
        return {"Tuul": None, "Päike": None}
    try:
        return parse_installed_capacity(xml, start)
    except (ET.ParseError, TypeError, ValueError):
        return {"Tuul": None, "Päike": None}


def latest_weather_generation(frame, technologies, now):
    """Only sum contemporaneous, unambiguous observations. Missing data is not zero."""
    if frame.empty:
        return None, None
    selected = frame[frame["technology"].isin(technologies)].copy()
    selected["time_utc"] = pd.to_datetime(selected["time_utc"], utc=True, errors="coerce")
    selected["generation_mw"] = pd.to_numeric(selected["generation_mw"], errors="coerce")
    selected = selected.dropna(subset=["time_utc", "generation_mw"])
    selected = selected[(selected["time_utc"] <= now) & (selected["generation_mw"] >= 0)]
    if selected.empty:
        return None, None
    grouped = selected.groupby(["time_utc", "technology"])["generation_mw"]
    series = grouped.first().where(grouped.nunique() == 1).unstack().dropna()
    series = series[series.index >= now - pd.Timedelta(hours=3)]
    if series.empty:
        return None, None
    return float(series.iloc[-1].sum()), series.index[-1]


@st.cache_resource
def dashboard_refresh():
    return DashboardRefresh()


def load_price_snapshot(payload, first_day):
    try:
        fetched_at = pd.to_datetime(payload["fetched_at"], utc=True)
        if pd.isna(fetched_at):
            return pd.DataFrame(), None
        frame = pd.DataFrame(payload["prices"])
        frame["time_utc"] = pd.to_datetime(frame["timestamp"], unit="s", utc=True)
        frame["time_local"] = frame["time_utc"].dt.tz_convert(TALLINN)
        frame = frame[frame["time_local"].dt.date >= first_day]
        return frame, SourceStatus("Elering hinnad (andmekoopia)", True, fetched_at.isoformat(),
                                   "https://dashboard.elering.ee/api/nps/price")
    except (KeyError, ValueError, TypeError):
        return pd.DataFrame(), None


# Navigation uses stable paths so individual views can be bookmarked.
def _price_table(data, daily=False):
    key = "date" if daily else "time_local"
    cols = "flag" if daily else "region"
    wide = data.pivot_table(index=key, columns=cols, values="price", aggfunc="first").sort_index()
    wide.index = wide.index.strftime("%d.%m.%Y" if daily else "%d.%m.%Y %H:%M %Z")
    wide.index.name = "Kuupäev" if daily else "Eesti aeg"
    wide = wide.rename(columns={r: f"{COUNTRY_FLAGS[r]} {r}" for r in REGIONS})
    return wide.reset_index()


def _spot_price_grid(data, first_day, days, regions):
    """Align published observations to real quarter-hour starts in Tallinn time."""
    start = pd.Timestamp(first_day, tz=TALLINN)
    end = pd.Timestamp(first_day + timedelta(days=days), tz=TALLINN)
    slots = pd.date_range(start, end, freq="15min", inclusive="left")
    if data.empty:
        return pd.DataFrame(index=slots, columns=regions, dtype=float)
    wide = data.pivot_table(index="time_local", columns="region", values="price", aggfunc="first")
    return wide.reindex(index=slots, columns=regions)


def _spot_price_figure(wide, region, now_local, height=330):
    colors = {"EE": "#2786BF", "LV": "#BE5F49", "LT": "#B38A2A", "FI": "#2A9A82"}
    x = [(t.timestamp() - wide.index[0].timestamp()) / 60 + 7.5 for t in wide.index]
    labels = [t.strftime("%d.%m %H:%M %Z") for t in wide.index]
    current = [(t <= now_local < t + pd.Timedelta(minutes=15)) for t in wide.index]
    fig = go.Figure()
    if region == "Võrdlus":
        for r in wide.columns:
            fig.add_scatter(x=x, y=wide[r].tolist(), name=f"{COUNTRY_FLAGS[r]} {r}",
                            mode="lines", line=dict(color=colors[r], width=3 if r == "EE" else 1.8),
                            customdata=labels, connectgaps=False,
                            hovertemplate="%{customdata}<br>%{y:.2f} €/MWh<extra>%{fullData.name}</extra>")
    else:
        bar_colors = ["#E1A13B" if active else colors[region] for active in current]
        fig.add_bar(x=x, y=wide[region].tolist(), width=13, marker_color=bar_colors,
                    name=f"{COUNTRY_FLAGS[region]} {region}", customdata=labels,
                    hovertemplate="%{customdata}<br>%{y:.2f} €/MWh<extra></extra>")
    # Use elapsed minutes as coordinates so labels remain in Tallinn time in every browser.
    two_days = wide.index[0].date() != wide.index[-1].date()
    ticks = [i for i,t in enumerate(wide.index) if t.minute == 0 and t.hour % (12 if two_days else 3) == 0]
    ticktext = [wide.index[i].strftime("%d.%m %H:%M" if two_days else "%H:%M") for i in ticks]
    fig.update_layout(height=height, margin=dict(l=8,r=14,t=15,b=8), bargap=0.1,
                      yaxis=dict(title="€/MWh", zeroline=True), hovermode="x unified" if region == "Võrdlus" else "closest",
                      xaxis=dict(title="Eesti aeg", range=[0,len(x)*15], tickmode="array",
                                 tickvals=[x[i]-7.5 for i in ticks], ticktext=ticktext, tickangle=0),
                      showlegend=region=="Võrdlus", legend=dict(orientation="h",y=1.05))
    if region == "Võrdlus" and any(current):
        fig.add_vline(x=x[current.index(True)], line_dash="dash", line_color="#E1A13B")
    if two_days:
        midnight = next(i*15 for i,t in enumerate(wide.index) if t.date()!=wide.index[0].date())
        fig.add_vline(x=midnight,line_dash="dot",line_color="#8B97A5")
    return fig


def _render_spot_prices(data, now_local, key, height=330):
    today = now_local.date()
    tomorrow = today + timedelta(days=1)
    has_tomorrow = not data.empty and data["time_local"].dt.date.eq(tomorrow).any()
    left, right = st.columns([3,2])
    day = left.radio("Tarnepäev", ["Täna", "Homme", "Mõlemad"], horizontal=True, key=key+"_day")
    region = right.selectbox("Hinnapiirkond", REGIONS+["Võrdlus"], key=key+"_region",
                             format_func=lambda r: "Kõik piirkonnad" if r=="Võrdlus" else f"{COUNTRY_FLAGS[r]} {r}")
    if day == "Homme" and not has_tomorrow:
        st.info("Homse päeva hindu pole veel täielikult avaldatud.")
        source_link("elering_prices")
        return
    first_day = tomorrow if day=="Homme" else today
    days = 2 if day=="Mõlemad" and has_tomorrow else 1
    wide = _spot_price_grid(data, first_day, days, REGIONS)
    if day=="Mõlemad" and not has_tomorrow:
        st.info("Homse päeva hinnad lisanduvad pärast avaldamist.")
    fig = _spot_price_figure(wide, region, now_local, height=height)
    st.plotly_chart(fig, key=key+"_bars", use_container_width=True, config={"displayModeBar":False})
    st.caption("Iga tulp = üks avaldatud 15 minuti hind · kuldne = käimasolev periood." if region!="Võrdlus" and first_day==today else
               "Avaldatud hinnad, andmelünki ei täideta.")
    source_link("elering_prices")
    summary_region = "EE" if region=="Võrdlus" else region
    values = wide[summary_region].dropna()
    st.caption(f"{COUNTRY_FLAGS[summary_region]} {summary_region} · {first_day:%d.%m.%Y}" +
               (f" – {tomorrow:%d.%m.%Y}" if days==2 else "") + " · €/MWh" +
               (f" · {len(values)}/{len(wide)} avaldatud perioodi" if len(values)!=len(wide) else ""))
    a,b,c = st.columns(3)
    for col,label,value in [(a,"Miinimum",values.min()),(b,"Keskmine",values.mean()),(c,"Maksimum",values.max())]:
        col.metric(label, f"{value:.2f}" if pd.notna(value) else "—")
    st.markdown("**15 minuti hinnad (€/MWh)**")
    table = wide.rename(columns={r:f"{COUNTRY_FLAGS[r]} {r}" for r in REGIONS}).copy()
    table.index = table.index.strftime("%d.%m.%Y %H:%M %Z")
    table.index.name = "Eesti aeg"
    st.dataframe(table.reset_index().style.format(precision=2, na_rep="—"), hide_index=True,
                 use_container_width=True, height=400)
    source_link("elering_prices", note="— = selle perioodi hind puudub; väärtusi ei tuletata.")


@st.fragment
def _interactive_prices(fig, table, key, monthly=False):
    label = "Kuude keskmised" if monthly else "Graafiku hinnad"
    fig.update_traces(mode="lines+markers", marker_size=6 if monthly else 4, selector=dict(type="scatter"))
    fig.update_layout(clickmode="event+select", hovermode="closest")
    event = st.plotly_chart(fig, key=key, use_container_width=True,
                            on_select="rerun", selection_mode="points")
    clicked = bool(event.selection.points)
    st.caption("Tabeli avamiseks vajuta tulbal või graafiku punktil või kasuta lülitit.")
    signature = str(event.selection.points)
    if signature != st.session_state.get(key + "_last"):
        st.session_state[key + "_last"] = signature
        if clicked:
            st.session_state[key + "_visible"] = True
    if st.toggle(label + " · €/MWh", key=key + "_visible"):
        st.dataframe(table.style.format(precision=2, na_rep="—"), hide_index=True, use_container_width=True)


def _annual_prices(now_local):
    start = datetime(now_local.year, 1, 1, tzinfo=TALLINN)
    st.subheader(f"{now_local.year}. aasta elektrihinnad")
    with st.spinner("Laadin aasta päev-ette hindu…"):
        history, errors = load_electricity_price_history(now_local.timetuple().tm_yday + 1, now_local.date().isoformat())
        recent, _ = load_short_prices()
    raw = pd.concat([history, recent], ignore_index=True)
    if raw.empty:
        st.warning("Hinnaandmed puuduvad.")
        return
    raw = raw.drop_duplicates(["region", "time_utc"], keep="last")
    raw = raw[raw["region"].isin(REGIONS) & (raw["time_local"] >= start) & (raw["time_local"] < now_local)].dropna(subset=["price"])
    if raw.empty:
        st.info("Aasta esimesed hinnad pole veel saadaval.")
        return
    raw = raw.sort_values(["region", "time_utc"]).copy()
    elapsed = (pd.Timestamp(now_local) - raw["time_utc"]).dt.total_seconds() / 3600
    raw["hours"] = elapsed.clip(upper=0.25)
    raw["value"] = raw["hours"] * raw["price"]
    raw["month"] = raw["time_local"].dt.strftime("%Y-%m")
    m = raw.groupby(["region", "month"], as_index=False)[["hours", "value"]].sum()
    m["mean"] = m["value"] / m["hours"]
    groups = m.groupby("region")
    m["ytd"] = groups["value"].cumsum() / groups["hours"].cumsum()
    expected = (now_local.timestamp() - start.timestamp()) / 3600
    totals = groups["hours"].sum().reindex(REGIONS, fill_value=0)
    missing = totals.index[(totals - expected).abs() > 0.001].tolist()
    if missing:
        st.warning("Andmelüngad (" + ", ".join(missing) + "). Keskmised hõlmavad ainult olemasolevaid turuperioode.")
    st.caption(f"1. jaanuar – {now_local:%d.%m.%Y kell %H:%M} Eesti aja järgi · €/MWh. Jooksev kuu on pooleli.")
    import plotly.graph_objects as go
    fig = go.Figure()
    for col, region, color in zip(st.columns(4), REGIONS, ["#1579c4", "#cf5640", "#15845e", "#8d60bc"]):
        g = m[m["region"] == region]
        if g.empty:
            col.metric(flag_label(region), "—")
            continue
        avg = g["ytd"].iloc[-1]
        col.metric(flag_label(region) + " · aasta algusest", f"{avg:.2f}")
        for field, dash, name in [("mean", "solid", "kuu"), ("ytd", "dot", "aasta algusest")]:
            fig.add_scatter(x=g["month"], y=g[field], name=f"{region} · {name}", legendgroup=region,
                            line=dict(color=color, dash=dash, width=3 if region == "EE" else 1.7),
                            hovertemplate="%{y:.2f} €/MWh")
    fig.update_layout(hovermode="x unified", xaxis_type="category", yaxis_title="€/MWh",
                      legend=dict(orientation="h"), height=490)
    table = m.sort_values(["month", "region"], ascending=[False, True])[["month", "region", "mean", "ytd"]].copy()
    table.columns = ["Kuu", "Piirkond", "Kuu €/MWh", "Aasta algusest €/MWh"]
    table["Piirkond"] = table["Piirkond"].map(flag_label)
    _interactive_prices(fig, table, "annual_plot", True)
    source_link("elering_prices")


@st.fragment(run_every=900)
def render_price_page(route, futures_snapshot, eu_da_snapshot, eu_da_status):
    now_local = datetime.now(TALLINN)
    today = now_local.date()
    tomorrow = today + timedelta(days=1)
    if route == "kaart":
        eu_da_snapshot, eu_da_status = load_eu_day_ahead_snapshot()
    with st.container():
        if route == "kuud":
            _annual_prices(now_local)
        elif route == "spot":
            prices, price_status = load_short_prices()
            prices = published_day_ahead_prices(prices, now_local)
            if not prices.empty:
                prices = prices[prices["time_local"].dt.date.between(today, tomorrow)]
            st.markdown("### Regionaalsed päeva-ette hinnad")
            st.caption("🇪🇪/🇱🇻/🇱🇹/🇫🇮 Nord Pool päev-ette hinnad Eleringi avalikust NPS API-st.")

            if prices.empty:
                st.error(price_status.error or "Andmed pole saadaval")
            else:
                _render_spot_prices(prices, now_local, "region_spot", height=410)

        elif route == "kaart":
            st.markdown("### 🗺️ EL päev-ette hinnakaardid")
            st.caption(
                "ENTSO-E Transparency Platform A44 päev-ette hinnad. Mitme hinnapiirkonnaga riigi puhul "
                "värvitakse riik hinnapiirkondade lihtsa aritmeetilise keskmise järgi; see on BalticPulse'i agregatsioon, mitte ametlik riigihind."
            )
            _today_str = today.isoformat()
            _tomorrow_str = tomorrow.isoformat()
            _map_today = _eu_map_df(eu_da_snapshot, _today_str)
            _map_tomorrow = _eu_map_df(eu_da_snapshot, _tomorrow_str)
            _m1, _m2 = st.columns(2)
            with _m1:
                _render_eu_price_map(_map_today, f"Täna · {today:%d.%m.%Y}", _eu_marginal_screening(_map_today, _today_str))
            with _m2:
                if not _map_tomorrow.empty:
                    _render_eu_price_map(_map_tomorrow, f"Homme · {tomorrow:%d.%m.%Y}", _eu_marginal_screening(_map_tomorrow, _tomorrow_str))
                else:
                    st.info("Homse päeva hindu pole veel andmeallikas saadaval.")
            st.caption(
                "Marginaaltehnoloogia: ajaloolise tootmisreaktsiooni hinnang, mitte tuvastatud börsipakkumine. "
                "Sarnase hinnataseme ja kellaajaga ajaloolistes tundides võrreldakse juhitava tootmise muutust hinnamuutusega. "
                "Prognoos + reaktsioon = sarnane prognoositud tarbimine miinus avaldatud tuule/päikese prognoos ja tootmisreaktsioon; kulu lisandudes kolm kooskõlalist signaali. Kulu + reaktsioon = kaks signaali; tootmisreaktsioon = üks statistiline signaal; "
                "lai võrdlus või ainult kuluvaste = nõrgem tõend. Võrdse hinnaga ühendatud tsoonide puhul jääb päritolu lahtiseks. "
                "Protsendid on kõigist tarnepäeva 15-minuti perioodidest (mitme hinnatsooni riigis tsooni-perioodidest); kuvatud on kuni kolm suurimat üksikkandidaati ja kaks suurimat konkureerivate kandidaatide kombinatsiooni. "
                "UMM arvestab enne D−1 kell 12 Kesk-Euroopa aja järgi avaldatud tootmiskatkestusi; seadme ajaloo puudumisel piiratakse tehnoloogia nominaalvõimsust. Tuule, päikese, tarbimise ja importpakkumiste tegelikku marginaalsust selle meetodiga ei tuvastata."
            )
            with st.expander("Mudeli andmekate ja ajalooline kontroll"):
                import json
                try:
                    _mr=json.loads((Path(__file__).resolve().parent/"data/marginal_response.json").read_text(encoding="utf-8"))
                except (OSError,ValueError):
                    _mr={}
                if _mr:
                    st.caption(f"Arvutatud {_mr.get('generated_at','')[:16]} UTC · ajalooline periood {_mr.get('history_from')}–{_mr.get('history_to')}")
                    _val=[{"Piirkond":z,"Hinnaperioode":v["price_periods"],"Kandidaadiga":v["candidate_periods"],
                           "Tegelik toodang teada":v["actual_known"],"Vähemalt üks kandidaat töötas":v["at_least_one_operating"],"Prognoosiga kontrollitud":v.get("forecast_conditioned"),"Prognoosiga kandidaat töötas":v.get("forecast_operating"),"Prognoosita kandidaat töötas":v.get("baseline_operating"),"Prognoosita tegelik toodang teada":v.get("baseline_actual_known")}
                          for z,v in _mr.get("validation",{}).items()]
                    if _val:st.dataframe(pd.DataFrame(_val),hide_index=True,use_container_width=True)
                    st.caption("Viimase 7 ajaloolise päeva kontroll: kandidaadi töötamine ei tõesta marginaalpakkumist; kuluarvutus kasutab EEX D−2 või kuni 3 päeva vanemat proksit.")
                    _zone_rows=[{"Tarnepäev":d,"Hinnapiirkond":z,"Hinnaperioode":v["price_periods"],
                                 "Ajaloolisi hinnamuutusi":v["historical_events"],"Tootmisallikas":v.get("production_source","ENTSO-E A75"),"Prognoosiga perioode":v.get("residual_forecast_periods"),"Ajaloolisi hinnaperioode":v.get("historic_price_periods"),"Ajaloolisi tootmisperioode":v.get("historic_production_periods"),"Kandidaadiga":v["candidate_periods"],
                                 "Kokku":v["periods"]} for d,zones in _mr.get("days",{}).items() for z,v in zones.items()]
                    if _zone_rows:st.dataframe(pd.DataFrame(_zone_rows),hide_index=True,use_container_width=True)
                else:
                    st.info("Euroopa hinnangute arvutus on käivitamisel.")
                st.caption("Eelmise mudeli 28 päeva kontrollis ei läbinud ükski 10 752 perioodist kõiki prognooside ja netopositsiooni kontrolle.")
            st.markdown("[IEA marginaalse tootmismuutuse meetod](https://www.iea.org/files/e604f400-037e-43c3-88de-6bcb7af3e064/Real-timeCO2emissionsfromelectricity-documentation.pdf) · "
                        "[ZEW metoodika](https://www.zew.de/fileadmin/FTP/dp/dp19031.pdf) · "
                        "[ENTSO-E Transparency Platform](https://transparency.entsoe.eu/) · "
                        "[Nord Pool päev-ette hinnad](https://data.nordpoolgroup.com/auction/day-ahead/prices) · "
                        "[Fraunhofer Energy-Charts (CC BY 4.0)](https://www.energy-charts.info/api.html)")
            if not eu_da_status.get("ok"):
                st.warning(f"EL hinnakaardi snapshot: {eu_da_status.get('error')}")
            elif eu_da_snapshot.get("updated_at"):
                _map_updated = pd.to_datetime(eu_da_snapshot.get("updated_at"), utc=True, errors="coerce")
                if pd.notna(_map_updated):
                    st.caption(f"Kaardi snapshot uuendatud {_map_updated.tz_convert(TALLINN):%d.%m.%Y %H:%M}.")

        elif route == "ajalugu":
            st.markdown("#### Ajaloolised päev-ette hinnad")

            price_period = st.segmented_control(
                "Periood",
                ["1 nädal", "1 kuu", "1 aasta", "5 aastat"],
                default="1 kuu",
                key="electricity_history_period",
            )
            hist_regions = st.multiselect(
                "Ajaloo piirkonnad", REGIONS, default=REGIONS, key="price_history_regions", format_func=flag_label
            )

            if not hist_regions or not price_period:
                st.info("Vali periood ja vähemalt üks piirkond.")
                return
            with st.spinner(f"Laadin perioodi „{price_period}“ (juba laaditud andmed avanevad vahemälust)..."):
                hist_df, hist_errors = load_electricity_price_history(_history_days(price_period), now_local.strftime("%Y-%m-%d-%H") + str(now_local.minute // 15))
            loaded_period = price_period

            if not hist_df.empty:
                h = hist_df[hist_df["region"].isin(hist_regions)].copy()

                if h.empty:
                    st.info("Valitud piirkondade andmed puuduvad.")
                    return
                if loaded_period in ("1 aasta", "5 aastat"):
                    rows = []
                    for region, g in h.groupby("region"):
                        g = g.sort_values("time_utc").copy()
                        g["duration_h"] = _price_interval_hours(g)
                        g["day"] = g["time_local"].dt.date
                        for day, d in g.groupby("day"):
                            denom = d["duration_h"].sum()
                            avg = (d["price"] * d["duration_h"]).sum() / denom if denom > 0 else d["price"].mean()
                            rows.append({"date": pd.Timestamp(day), "flag": flag_label(region), "price": avg})
                    chart_df = pd.DataFrame(rows)
                    fig = px.line(
                        chart_df, x="date", y="price", color="flag",
                        labels={"date":"Kuupäev","price":"Päeva keskmine €/MWh","flag":"Piirkond"},
                    )
                else:
                    fig = px.line(
                        h.assign(flag=h["region"].map(COUNTRY_FLAGS)), x="time_local", y="price", color="flag",
                        labels={"time_local":"Aeg","price":"€/MWh","flag":"Piirkond"},
                    )

                st.plotly_chart(fig, use_container_width=True)
                daily = loaded_period in ("1 aasta", "5 aastat")
                st.dataframe(_price_table(chart_df if daily else h, daily).style.format(precision=2, na_rep="—"),
                             hide_index=True, use_container_width=True)
                source_link("elering_prices", note="historical Nord Pool day-ahead prices")

                errs = hist_errors
                if errs:
                    with st.expander("Ajaloo päringu hoiatused"):
                        for err in errs[:20]:
                            st.write(f"• {err}")

            else:
                st.warning("Hinnaajalugu ei õnnestunud laadida.")
        elif route == "forward":
            st.markdown("#### ⚡ Elektri forward-vaade")
            st.caption(
                "Euronext Nord Pool Power Futures. Nordic SYS on süsteemihinna futuur; "
                "🇫🇮 implied = SYS + Helsinki EPAD; 🇱🇹 implied = SYS + Vilnius EPAD. "
                "Kuvatakse viimase eduka GitHub snapshot'i settlement-hinnad."
            )

            pkey = _future_key_rows(futures_snapshot, "power")
            pcurve = _future_curve_rows(futures_snapshot, "power")
            _render_futures_market_state(_futures_market_state("power", futures_snapshot))
            pmeta = futures_snapshot.get("power", {}) if futures_snapshot else {}
            p_updated = pd.to_datetime(futures_snapshot.get("updated_at"), utc=True, errors="coerce") if futures_snapshot else pd.NaT

            if pkey.empty:
                _f_updated, _f_errors = _futures_diag(futures_snapshot, "power")
                st.warning(
                    f"Elektrifutuuride viimast hinnaseeriat pole saadaval. Snapshot: {_f_updated}. "
                    "Kontrolli GitHub Actions → Update BalticPulse futures."
                )
                if _f_errors:
                    with st.expander("Elektrifutuuride diagnostika", expanded=True):
                        for err in _f_errors:
                            st.write(f"• {err}")
            else:
                if pd.notna(p_updated):
                    st.caption(f"Futuuride snapshot uuendatud: {p_updated.tz_convert(TALLINN).strftime('%d.%m.%Y %H:%M')}")
                st.dataframe(
                    pkey,
                    hide_index=True,
                    use_container_width=True,
                    column_config={
                        "settlement": st.column_config.NumberColumn("Settlement €/MWh", format="%.2f"),
                        "open_interest": st.column_config.NumberColumn("Open interest", format="%.0f"),
                    },
                )
                source_links(("euronext_power", "settlement prices"), ("futures_snapshot", "GitHub Actions snapshot"))

                if not pcurve.empty:
                    curve_sel = st.multiselect(
                        "Forward curve",
                        sorted(pcurve["series"].dropna().unique().tolist()),
                        default=[x for x in ["Nordic SYS", "FI implied", "LT implied"] if x in set(pcurve["series"])],
                        key="power_future_curve_series",
                        format_func=lambda value: value.replace("FI implied", "🇫🇮 implied").replace("LT implied", "🇱🇹 implied"),
                    )
                    pc = pcurve[pcurve["series"].isin(curve_sel)].copy()
                    if not pc.empty:
                        pc["delivery_start"] = pd.to_datetime(pc["delivery_start"], errors="coerce")
                        pc["series_label"] = pc["series"].str.replace("FI implied", "🇫🇮 implied", regex=False).str.replace("LT implied", "🇱🇹 implied", regex=False)
                        fig = px.line(
                            pc.sort_values("delivery_start"), x="delivery_start", y="settlement",
                            color="series_label", markers=True,
                            hover_data=[c for c in ["delivery", "open_interest", "source_product"] if c in pc.columns],
                            labels={"delivery_start":"Tarneperioodi algus", "settlement":"€/MWh", "series_label":"Forward"},
                            title="Elektri forward curve",
                        )
                        st.plotly_chart(fig, use_container_width=True)
                        source_links(("euronext_power", "forward curve"), ("futures_snapshot", "GitHub Actions snapshot"))
                st.caption("Allikas: Euronext Amsterdam — Nordic System Price Futures, Helsinki EPAD ja Vilnius EPAD.")




GAS_AREAS = ["LVA-EST", "FIN", "LTU", "TTF"]


def _gas_history_frame(today):
    data = load_gas_ngp_history(today.isoformat())
    parts = []
    archive = Path(__file__).resolve().parent / "data" / "ngp_daily.csv"
    if archive.exists():
        saved = pd.read_csv(archive)
        parts.append(saved[saved["area"].isin(GAS_AREAS)])
    parts.extend(d.assign(area=area) for area, (d, _) in data.items() if not d.empty)
    if not parts:
        return pd.DataFrame()
    df = pd.concat(parts, ignore_index=True)
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    return df[df["date"] < pd.Timestamp(today)].drop_duplicates(["area", "date"], keep="last").sort_values("date")


def _gas_table(data):
    wide = data.pivot(index="date", columns="area", values="price_eur_mwh")
    wide = wide.reindex(columns=[a for a in GAS_AREAS if a in wide]).sort_index(ascending=False)
    wide.index = wide.index.strftime("%d.%m.%Y")
    wide.index.name = "Gaasipäev"
    return wide.reset_index()


def _gas_year(df, today):
    start = pd.Timestamp(today.year, 1, 1)
    df = df[df["date"] >= start].copy()
    if df.empty:
        st.info("Sel aastal pole veel lõplikke hindu.")
        return
    df["month"] = df["date"].dt.strftime("%Y-%m")
    m = df.groupby(["area", "month"], as_index=False).agg(
        mean=("price_eur_mwh", "mean"), low=("price_eur_mwh", "min"),
        high=("price_eur_mwh", "max"), days=("date", "size"), last=("date", "max"),
        total=("price_eur_mwh", "sum"))
    by_area = m.groupby("area")
    count = by_area["days"].cumsum()
    complete = count.eq((m["last"] - start).dt.days + 1)
    m["ytd"] = (by_area["total"].cumsum() / count).where(complete)
    if not complete.all():
        st.info("EEX-i 60 päeva andmeid täiendab BalticPulse’i päevahindade arhiiv. Osalise kuu keskmine põhineb tabelis näidatud päevadel. Aasta keskmine eeldab katkematut aegrida 1. jaanuarist.")
    st.caption(f"Lõplikud päevahinnad · {df.date.min():%d.%m.%Y} – {df.date.max():%d.%m.%Y} · €/MWh")
    fig = px.line(m, x="month", y="mean", color="area", markers=True,
                  labels={"area":"Piirkond", "month":"Kuu", "mean":"Kuu keskmine €/MWh"},
                  category_orders={"area": GAS_AREAS})
    fig.update_xaxes(type="category")
    for col, area, trace in zip(st.columns(4), GAS_AREAS, [next((t for t in fig.data if t.name == a), None) for a in GAS_AREAS]):
        if trace is None:
            col.metric(area, "—")
            continue
        g = m[m.area == area]
        last = g.iloc[-1]
        if pd.notna(last.ytd):
            col.metric(area + " · aasta algusest", f"{last.ytd:.2f}")
            fig.add_scatter(x=g.month, y=g.ytd, name=area + " · aasta algusest",
                            line=dict(color=trace.line.color, dash="dot"))
        else:
            col.metric(area + " · " + last.month, f"{last['mean']:.2f}")
    table = m.sort_values(["month", "area"], ascending=[False, True])[["month","area","days","mean","ytd","low","high"]].copy()
    table.columns = ["Kuu","Piirkond","Päevi","Kuu €/MWh","Aasta algusest €/MWh","Min €/MWh","Max €/MWh"]
    _interactive_prices(fig, table, "gas_year_chart", True)


def _gas_daily(today, ranking):
    dates = [today, today + timedelta(days=1)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(load_ngp_current, GAS_AREAS))
    frames = [d.assign(area=a) for a, (d, _) in zip(GAS_AREAS, results) if not d.empty]
    if not frames:
        st.warning("EEX-i jooksvaid hindu ei õnnestunud laadida.")
        return
    x = pd.concat(frames, ignore_index=True)
    x["date"] = pd.to_datetime(x["delivery_date"])
    x = x[x.date.dt.date.isin(dates)].sort_values("date")
    st.caption("EEX NGP · jooksvad gaasipäeva indeksid võivad muutuda. LVA-EST on Eesti ja Läti ühine hinnapiirkond. TTF on Madalmaade kauplemispunkt.")
    if not ranking and not x.empty:
        fig = px.line(x.assign(day=x.date.dt.strftime("%d.%m.%Y")), x="day", y="price_eur_mwh",
                      color="area", markers=True, labels={"day":"Gaasipäev", "area":"Piirkond","price_eur_mwh":"€/MWh"})
        fig.update_xaxes(type="category")
        _interactive_prices(fig, _gas_table(x), "gas_today_chart")
    for col, day, title in zip(st.columns(2), dates, ["Täna", "Homme"]):
        with col:
            st.markdown(f"#### {title} · {day:%d.%m.%Y}")
            g = x[x.date.dt.date == day][["area", "price_eur_mwh"]].copy()
            if g.empty:
                st.info("Selle gaasipäeva hindu pole saadaval.")
                continue
            g.columns = ["Piirkond", "€/MWh"]
            g["€/MWh"] = g["€/MWh"].round(2)
            g = g.sort_values("€/MWh").reset_index(drop=True)
            if ranking:
                g.insert(0, "Koht", g["€/MWh"].rank(method="min").astype(int))
                ee = g[g.Piirkond == "LVA-EST"]
                if not ee.empty:
                    st.info(f"🇪🇪🇱🇻 LVA-EST · **{ee.iloc[0]['Koht']}. kohal** {len(g)} piirkonna seas · **{ee.iloc[0]['€/MWh']:.2f} €/MWh**")
                else:
                    st.caption("Eesti–Läti hind puudub.")
                bars = px.bar(g, x="€/MWh", y="Piirkond", orientation="h", text_auto=".2f",
                              color=g.Piirkond.eq("LVA-EST"), color_discrete_map={True:"#1978be",False:"#93b2bd"})
                bars.update_layout(showlegend=False, height=265, margin=dict(t=10,b=10))
                bars.update_yaxes(categoryorder="array", categoryarray=g.Piirkond.tolist(), autorange="reversed")
                st.plotly_chart(bars, key="gas_compare_" + str(day), use_container_width=True)
            st.dataframe(g.style.format({"€/MWh":"{:.2f}"}), hide_index=True, use_container_width=True)


@st.fragment(run_every=900)
def render_gas_page(route):
    today = datetime.now(TALLINN).date()
    if route in ("ngp", "gaasivordlus"):
        st.subheader("Gaasihindade võrdlus" if route == "gaasivordlus" else "Gaasihinnad täna ja homme")
        _gas_daily(today, route == "gaasivordlus")
        source_link("eex_ngp")
        return
    if route in ("gaasikuud", "gaasiajalugu"):
        st.subheader(f"{today.year}. aasta gaasihinnad" if route == "gaasikuud" else "Gaasihinna ajalugu · EEX NGP")
        df = _gas_history_frame(today)
        if df.empty:
            st.warning("Lõplikke gaasihindu ei õnnestunud laadida.")
            return
        if route == "gaasikuud":
            _gas_year(df, today)
        else:
            period = st.segmented_control("Periood", ["7 päeva","30 päeva","60 päeva","1 aasta","Kogu arhiiv"], default="30 päeva")
            areas = st.multiselect("Piirkonnad", GAS_AREAS, default=GAS_AREAS)
            if not period or not areas:
                st.info("Vali periood ja vähemalt üks piirkond.")
                return
            cutoff = (df.date.min() if period == "Kogu arhiiv" else
                      pd.Timestamp(today) - pd.DateOffset(years=1) if period == "1 aasta" else
                      pd.Timestamp(today) - pd.Timedelta(days=int(period.split()[0])))
            x = df[df.area.isin(areas) & (df.date >= cutoff)]
            if not x.empty:
                st.caption(f"Arhiiv ja EEX · olemasolevad andmed {x.date.min():%d.%m.%Y} – {x.date.max():%d.%m.%Y}. Puuduvaid päevi ei täideta.")
            if x.empty:
                st.info("Valitud perioodi andmed puuduvad.")
                return
            fig = px.line(x, x="date", y="price_eur_mwh", color="area", markers=True,
                          labels={"date":"Gaasipäev","price_eur_mwh":"€/MWh","area":"Piirkond"})
            st.plotly_chart(fig, use_container_width=True)
            st.dataframe(_gas_table(x).style.format(precision=2, na_rep="—"), hide_index=True, use_container_width=True)
        source_link("eex_ngp")
        return
    if route == "ttf":
        futures_snapshot, _ = load_futures_snapshot()
    if route == "hoidlad":
        storage_df, storage_status = load_storage(secret("GIE_AGSI_API_KEY"))
    with st.container():
        if route == "hoidlad":
            st.markdown("## Gaasivarud")
            st.caption("EL ja Inčukalnsi täituvus ning gaasivarude operatiivne seis.")
            st.markdown("### EL ja Läti gaasihoidlad — GIE AGSI+")
            st.caption("AGSI+ avaldab eelmise gaasipäeva lõpu seisu iga päev. BalticPulse kontrollib uut kirjet iga 5 minuti järel; intraday hoidlanäit puudub.")
            if storage_df.empty:
                st.warning(storage_status.error or "AGSI+ andmeid ei kuvata, sest GIE API võti puudub või päring ebaõnnestus.")
                st.code('GIE_AGSI_API_KEY = "sinu-võti"', language="toml")
            else:
                sort_col = "gas_day" if "gas_day" in storage_df.columns else storage_df.columns[0]
                latest = storage_df.sort_values(sort_col).groupby("scope").tail(1)
                cols = st.columns(max(1, len(latest)))
                for col, (_, row) in zip(cols, latest.iterrows()):
                    with col:
                        fill = row.get("full")
                        stored = row.get("gasInStorage")
                        st.metric(f"{row.get('scope')} täituvus", f"{fill:.1f}%" if pd.notna(fill) else "—")
                        details = []
                        if pd.notna(stored):
                            details.append(f"Laos {stored:.1f} TWh")
                        if pd.notna(row.get("workingGasVolume")):
                            details.append(f"töömaht {row.get('workingGasVolume'):.1f} TWh")
                        if pd.notna(row.get("gas_day")):
                            details.append(f"gaasipäev {pd.Timestamp(row.get('gas_day')).date()}")
                        st.caption(" · ".join(details))

                if "gas_day" in storage_df.columns and "full" in storage_df.columns:
                    chart = storage_df.dropna(subset=["gas_day", "full"]).copy().sort_values("gas_day")
                    # Keep only a useful recent window even if AGSI returns more rows.
                    latest_day = chart["gas_day"].max()
                    chart = chart[chart["gas_day"] >= latest_day - pd.Timedelta(days=30)]
                    if not chart.empty:
                        fig = px.line(chart, x="gas_day", y="full", color="scope", markers=True,
                                      labels={"gas_day": "Gaasipäev", "full": "Täituvus %", "scope": "Piirkond"})
                        st.plotly_chart(fig, use_container_width=True)
                        source_link("gie_agsi", note="storage history")

                source_badge("GIE AGSI+", storage_status.ok,
                             f"Kontrollitud {pd.to_datetime(storage_status.fetched_at, utc=True).tz_convert(TALLINN):%d.%m.%Y %H:%M} · "
                             f"{storage_status.error or storage_status.note or 'andmed saadaval'}")

        elif route == "ttf":
            st.markdown("#### 🔥 TTF forward-vaade")
            st.caption(
                "ICE Endex Dutch TTF Natural Gas Futures (vähemalt 15 min viitega). "
                "M+1 / Q+1 / Y+1 on futuurid, mitte prognoos tulevasest spot-hinnast."
            )
            gkey = _future_key_rows(futures_snapshot, "gas")
            gcurve = _future_curve_rows(futures_snapshot, "gas")
            _render_futures_market_state(_futures_market_state("gas", futures_snapshot))
            gmeta = futures_snapshot.get("gas", {}) if futures_snapshot else {}
            if gkey.empty:
                _g_updated, _g_errors = _futures_diag(futures_snapshot, "gas")
                st.warning(
                    f"TTF futuuride viimast hinnaseeriat pole saadaval. Snapshot: {_g_updated}. "
                    "Allikas: ICE Endex delayed market data."
                )
                if _g_errors:
                    with st.expander("TTF futuuride diagnostika", expanded=True):
                        for err in _g_errors:
                            st.write(f"• {err}")
            else:
                st.dataframe(
                    gkey,
                    hide_index=True,
                    use_container_width=True,
                    column_config={
                        "last": st.column_config.NumberColumn("Viimane €/MWh", format="%.3f"),
                        "volume": st.column_config.NumberColumn("Volume", format="%.0f"),
                    },
                )
                source_links(("ice_ttf", "delayed futures data"), ("futures_snapshot", "GitHub Actions snapshot"))
                if not gcurve.empty:
                    gc = gcurve.copy()
                    gc["delivery_start"] = pd.to_datetime(gc["delivery_start"], errors="coerce")
                    gc = gc.dropna(subset=["delivery_start", "last"]).sort_values("delivery_start")
                    if not gc.empty:
                        fig = px.line(
                            gc, x="delivery_start", y="last", markers=True,
                            hover_data=[c for c in ["contract", "volume", "time"] if c in gc.columns],
                            labels={"delivery_start":"Tarneperioodi algus", "last":"€/MWh"},
                            title="Dutch TTF forward curve — ICE Endex",
                        )
                        _interactive_prices(fig, gc[["delivery_start", "last"]].rename(columns={"delivery_start":"Tarneperioodi algus", "last":"€/MWh"}), "gas_forward_plot")
                        source_links(("ice_ttf", "forward curve"), ("futures_snapshot", "GitHub Actions snapshot"))
                st.caption("Allikas: ICE Endex Dutch TTF Natural Gas Futures; turuandmed on ICE järgi vähemalt 15 min viitega.")


TOC = (
    ("1. Elektrihinnad", "kuud", "Aasta ülevaade", "⚡ Elektrihinnad", "kuuhinnad aasta keskmised"),
    ("1. Elektrihinnad", "spot", "1.1 Täna ja homme", "⚡ Elektrihinnad", "nord pool börs"),
    ("1. Elektrihinnad", "kaart", "1.2 Euroopa hinnakaart", "⚡ Elektrihinnad", "el"),
    ("1. Elektrihinnad", "ajalugu", "1.3 Hinnaajalugu", "⚡ Elektrihinnad", "ajaloolised"),

    ("1. Elektrihinnad", "forward", "1.4 Elektrifutuurid", "⚡ Elektrihinnad", "forward epad"),
    ("2. Gaas", "gaasikuud", "Aasta ülevaade", "Gaas", "gaasihinnad kuuhinnad eex ngp"),
    ("2. Gaas", "ngp", "2.1 Täna ja homme", "Gaas", "gaasihinnad ngp eex spot"),
    ("2. Gaas", "gaasivordlus", "2.2 Piirkondade hinnavõrdlus", "Gaas", "eesti läti leedu soome ttf"),
    ("2. Gaas", "gaasiajalugu", "2.3 Hinnaajalugu", "Gaas", "gaasihinna ajalugu ngp"),
    ("2. Gaas", "ttf", "2.4 TTF futuurid", "Gaas", "forward"),
    ("2. Gaas", "hoidlad", "2.5 Gaasivarud", "Gaas", "agsi läti hoidlad"),
    ("3. Vedelkütused", "kytused", "Ülevaade", "Vedelkütused", "bensiin diisel tanklahinnad"),
    ("3. Vedelkütused", "tanklahinnad", "3.1 Tänased tanklahinnad", "Vedelkütused", "diisel bensiin 95 jaehind"),
    ("3. Vedelkütused", "kytuseajalugu", "3.2 Hinnaajalugu", "Vedelkütused", "ajalugu bensiin diisel nädal päev"),
    ("3. Vedelkütused", "maailmaturg", "3.3 Maailmaturuhinnad", "Vedelkütused", "nafta brent wti bensiin diisel spot"),
    ("3. Vedelkütused", "kytusefutuurid", "3.4 Futuurid", "Vedelkütused", "brent nafta gasoil rbob diisel bensiin"),
    ("4. Elektrisüsteem", "baltikum", "4.1 Tootmine ja tarbimine", "🏭 Baltikumi süsteem", "tuul päike taastuvenergia bilanss"),
    ("4. Elektrisüsteem", "tootmine", "4.2 Tootmisliigid", "🌐 ENTSO-E", "entso-e tuul päike"),
    ("4. Elektrisüsteem", "vood", "4.3 Piiriülesed vood", "🌐 ENTSO-E", "estlink soome läti entso-e"),
    ("5. Rikked ja piirangud", "umm", "5.1 Mõjutatud võimsused", "Mõjutatud võimsused", "umm katkestused hooldus"),
    ("6. Nafta ja CO₂", "brent", "6.1 Brent ja CO₂ hind", "📈 Fundamentaalid", "eua co2 nafta futuurid"),
    ("7. Andmeallikad", "kvaliteet", "7.1 Andmekvaliteet", "✅ Andmekvaliteet", "metoodika reeglid"),
)


def latest_power(region, old_snapshot, backup, system, generation, load, now, previous, direct=()):
    """Select each measurement by its own UTC observation time, never fetch time."""
    best = {}
    now = pd.Timestamp(now).tz_convert("UTC")

    def consider(field, stamp, value, source):
        t = pd.to_datetime(stamp, errors="coerce", utc=True)
        v = pd.to_numeric(value, errors="coerce")
        if pd.isna(t) or pd.isna(v) or not (0 <= v < float("inf")):
            return
        if not now - pd.Timedelta(hours=24) <= t <= now:
            return
        if field not in best or t >= best[field]["time"]:
            best[field] = dict(time=t, mw=float(v), source=source)

    for f, key in [("production_mw", "generation_time"), ("consumption_mw", "load_time")]:
        consider(f, old_snapshot.get(key), old_snapshot.get(f), "ENTSO-E · koopia")
        for record in (previous.get(f, {}), backup.get(f, {})):
            consider(f, record.get("time"), record.get("mw"), record.get("source","ENTSO-E").split(" ·")[0] + " · koopia")

    def last(field, series, name):
        series = series.dropna().sort_index()
        series = series[(series.index <= now) & (series >= 0)]
        if not series.empty:
            consider(field, series.index[-1], series.iloc[-1], name)

    if not generation.empty:
        grid = generation.dropna(subset=["generation_mw"]).pivot_table(
            index="time_utc", columns="technology", values="generation_mw", aggfunc="sum")
        regular = grid.columns[grid.notna().mean() >= 0.8]
        whole = grid[regular].notna().all(axis=1)
        last("production_mw", grid.loc[whole].sum(axis=1, min_count=1), "ENTSO-E")
    if not load.empty:
        last("consumption_mw", load.set_index("time_utc")["load_mw"], "ENTSO-E")
    if region == "EE" and not system.empty:
        for f in ("production_mw", "consumption_mw"):
            if f in system:
                last(f, system.set_index("time_utc")[f], "Elering")
    for feed in direct:
        for field, point in feed.get(region, {}).items():
            if field == "production_mw" and point["source"] == "Statnett (hinnang)":
                field = "production_estimate"
            if field in ("production_mw", "consumption_mw", "production_estimate"):
                if field in best and point["source"] == "Statnett" and pd.to_datetime(point["time"], utc=True) == best[field]["time"]:
                    continue
                consider(field, point.get("time"), point.get("mw"), point["source"])
    return best


def overview_power(snapshots, previous_file, system, generation, loads, now, direct=()):
    import json
    from html import escape
    path = Path(__file__).resolve().parent / "data" / "power_latest.json"
    try:
        backup = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        backup = {}
    memory = st.session_state.setdefault("power_actuals", {})
    result = {}
    for region, row in snapshots.items():
        snap = dict(row)
        values = latest_power(region, snapshot_region(previous_file, region).get("current", {}),
                              backup.get(region, {}), system, generation[region][0], loads[region][0],
                              now, memory.get(region, {}), direct)
        memory[region] = values
        estimate = values.get("production_estimate")
        measured = values.get("production_mw")
        if (estimate and (not measured or estimate["time"] > measured["time"])
                and pd.Timestamp(now) - estimate["time"] <= pd.Timedelta(hours=3)):
            t = estimate["time"]
            snap["estimate_info"] = (f"Statnetti hinnang {estimate['mw']:.0f} MW · "
                                     f"{fmt_age(t)} · {t.tz_convert(TALLINN):%H:%M}")
        for f, key in [("production_mw","generation_time"), ("consumption_mw","load_time")]:
            item = values.get(f, {})
            t = item.get("time")
            snap[f], snap[key] = item.get("mw"), t
            if t is None:
                snap[f + "_info"] = "viimase 24 h näit puudub"
                continue
            minutes = (pd.Timestamp(now) - t).total_seconds() / 60
            status = "VANA · " if minutes > 180 else "Viibega · " if minutes > 30 else ""
            snap[f + "_info"] = (f"{status}{fmt_age(t)} · {t.tz_convert(TALLINN):%H:%M} · "
                                 + escape(item["source"]))
        result[region] = snap
    return result


def overview_price_means(history, prices, now_local):
    day = pd.Timestamp(now_local).normalize()
    end = day + pd.DateOffset(days=1)
    periods = {
        "day": (day, end),
        "tomorrow": (end, end + pd.DateOffset(days=1)),
        "month": (day.replace(day=1), end),
        "year": (day.replace(month=1, day=1), end),
    }
    raw = pd.concat([history, prices], ignore_index=True)
    if raw.empty:
        return {}
    raw = raw.dropna(subset=["price"]).drop_duplicates(["time_utc", "region"], keep="last")
    wide = raw.pivot(index="time_utc", columns="region", values="price")
    means = {}
    for label, (start, stop) in periods.items():
        slots = pd.date_range(start, stop, freq="15min", inclusive="left").tz_convert("UTC")
        means[label] = wide.reindex(slots).mean(skipna=False).to_dict()
    return means


def render_quick_overview(now_local, country_meta, snapshots, capacities, generation,
                          current_prices, ngp_current, prices, history):
    means = overview_price_means(history, prices, now_local)
    def number(value, decimals=0):
        if pd.isna(value):
            return "—"
        return f"{float(value):,.{decimals}f}".replace(",", " ").replace(".", ",")

    zones = {"EE":"LVA-EST", "LV":"LVA-EST", "LT":"LTU", "FI":"FIN"}
    cards = []
    for r in DASHBOARD_REGIONS:
        flag, name = country_meta[r]
        snap = snapshots[r]
        cap = capacities.get(r) or {}
        frame = generation.get(r, (pd.DataFrame(), None))[0]
        wind, _ = latest_weather_generation(frame, ("Wind Onshore", "Wind Offshore"), pd.Timestamp(now_local))
        solar, _ = latest_weather_generation(frame, ("Solar",), pd.Timestamp(now_local))
        def row(label, value):
            return f'<div class="bp-row"><span>{label}</span><b>{value}</b></div>'
        estimate_note = ('<div class="bp-age"><em>' + snap["estimate_info"] + '</em></div>') if snap.get("estimate_info") else ""
        cards.append(f"""
        <section class="bp-country">
          <div class="bp-name">{flag} {name}</div>
          <div class="bp-price"><span>Elekter praegu</span><strong>{number(current_prices.get(r),2)}</strong></div>
          <div class="bp-price"><span>Gaas</span><strong>{number(ngp_current.get(zones[r]),2)}</strong></div>
          <div class="bp-unit">€/MWh</div>
          {row("Tootmine",number(snap.get("production_mw")))}
          <div class="bp-age">{snap.get("production_mw_info","—")}</div>
          {estimate_note}
          {row("Tarbimine",number(snap.get("consumption_mw")))}
          <div class="bp-age">{snap.get("consumption_mw_info","—")}</div>
          {row("Taastuvtootmine",number(snap.get("renewable_mw")))}
          <div class="bp-unit">MW · toodang / paigaldatud</div>
          {row("Tuul",number(wind)+" / "+number(cap.get("Tuul")))}
          {row("Päike",number(solar)+" / "+number(cap.get("Päike")))}

        </section>""")
    st.html("""<style>
    .bp-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,205px),1fr));gap:12px}
    .bp-country{padding:16px;border:1px solid #8797aa55;border-radius:14px;background:#819abb09}
    .bp-name{font-weight:700;font-size:1.15rem;margin-bottom:12px}
    .bp-price,.bp-row{display:flex;justify-content:space-between;align-items:baseline;gap:6px;font-size:.88rem;line-height:1.8;font-variant-numeric:tabular-nums}
    .bp-price strong{font-size:1.38rem;line-height:1.45}
    .bp-country:first-child{border-color:#2188bc;background:#2188bc0b}
    .bp-unit,.bp-age{font-size:.76rem;opacity:.78;line-height:1.45}
    .bp-unit{border-bottom:1px solid #8797aa55;padding:5px 0;margin-bottom:5px}
    .bp-age{margin:0 0 7px;font-size:.73rem}
    </style><div class="bp-grid">""" + "".join(cards) + "</div>")
    st.caption("Elekter · käimasolev turuperiood. Gaas · tänase gaasipäeva EEX NGP, Eestil ja Lätil ühine. Kõik võimsused on megavattides. Näitaja all on mõõtmise vanus, Eesti kellaaeg ja allikas. Üle 30 min viibega, üle 3 h vana, üle 24 h näitu ei kuvata.")
    st.markdown("#### Keskmine elektri börsihind · €/MWh")
    rows = []
    for region in DASHBOARD_REGIONS:
        flag, name = country_meta[region]
        cells = "".join(
            f"<td>{number(means.get(period, {}).get(region), 2)}</td>"
            for period in ("day", "tomorrow", "month", "year")
        )
        rows.append(f'<tr><th scope="row">{flag} {name}</th>{cells}</tr>')
    st.html("""<style>
    .bp-means{overflow-x:auto}
    .bp-means table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
    .bp-means th,.bp-means td{text-align:right;padding:.55rem .65rem;border-bottom:1px solid #8797aa55}
    .bp-means th:first-child{text-align:left;white-space:nowrap}
    .bp-means thead,.bp-means tbody tr:first-child{background:#2188bc0b}
    @media(max-width:600px){.bp-means th,.bp-means td{font-size:.77rem;padding:.45rem .18rem}}
    </style><div class="bp-means"><table aria-label="Keskmine elektri börsihind eurodes megavatt-tunni kohta">
    <thead><tr><th>Riik</th><th>Täna</th><th>Homme</th><th>Kuu algusest</th><th>Aasta algusest</th></tr></thead>
    <tbody>""" + "".join(rows) + "</tbody></table></div>")
    st.caption("Homne keskmine ilmub pärast kogu päeva hindade avaldamist. Kuu ja aasta keskmised hõlmavad tänast päeva. Kriips tähistab puuduvaid või mittetäielikke andmeid. Allikas Elering · Eesti aeg.")
    left, right = st.columns(2)
    with left:
        st.markdown("#### Elektrihinnad · täna ja homme")
        p = prices if prices.empty else prices[prices["time_local"].dt.date.between(now_local.date(), now_local.date()+timedelta(days=1))]
        if p.empty:
            st.info("Elektrihinnad puuduvad.")
        else:
            _render_spot_prices(p, now_local, "overview_spot", height=310)
    with right:
        st.markdown("#### Gaasihinnad · täna")
        gas = pd.DataFrame([{"Piirkond": n, "€/MWh": ngp_current.get(k)}
                            for k,n in [("LVA-EST","Eesti–Läti"),("FIN","Soome"),("LTU","Leedu"),("TTF","TTF")]])
        if gas["€/MWh"].notna().any():
            chart = px.bar(gas.dropna(), x="Piirkond", y="€/MWh", text_auto=".2f",
                           color_discrete_sequence=["#168493"])
            chart.update_layout(height=320, margin=dict(t=20,b=10), xaxis_title=None)
            _interactive_prices(chart, gas, "home_gas_bars")
        else:
            st.info("Tänase gaasipäeva hindu pole saadaval.")
        source_link("eex_ngp")
    st.caption("Allikad · [Statnett](https://www.statnett.no/en/for-stakeholders-in-the-power-industry/data-from-the-power-system/), [Fingrid](https://www.fingrid.fi/en/electricity-market/power-system/), [AST](https://www.ast.lv/en/content/power-system-state-0), Elering, ENTSO-E ja Litgrid. Statnetti tootmishinnang võib sisaldada tootmisplaane ja kuvatakse ainult mõõtmisest uuema lisainfona.")


def dashboard_navigation():
    def page_for(slug, title):
        def show():
            render_dashboard(slug)
        show.__name__ = "view_" + slug
        return st.Page(show, title=title, url_path=slug, default=slug == "home")

    pages = {"home": page_for("home", "Kiirülevaade")}
    for _, slug, title, _, _ in TOC:
        pages[slug] = page_for(slug, title)
    current = st.navigation(list(pages.values()), position="hidden")
    with st.sidebar:
        st.markdown("## ⚡ BalticPulse")
        st.page_link(pages["home"], icon="🏠")
        query = st.text_input("Otsi sisukorrast", placeholder="Nt EstLink, TTF, UMM", label_visibility="collapsed").casefold().split()
        expand = st.toggle("Ava kõik peatükid")
        found = False
        for group in dict.fromkeys(row[0] for row in TOC):
            matches = [slug for section, slug, title, _, keywords in TOC
                       if section == group and all(word in f"{group} {title} {keywords}".casefold() for word in query)]
            if matches:
                found = True
                with st.expander(group, expanded=expand or bool(query) or current.url_path in matches):
                    for slug in matches:
                        st.page_link(pages[slug])
        if not found:
            st.caption("Vasteid ei leitud. Proovi lühemat otsisõna.")
    current.run()


def render_dashboard(route):
    selected_tab = next((row[3] for row in TOC if row[1] == route), "📌 Põhivaade")
    futures_snapshot, futures_snapshot_status = load_futures_snapshot()
    eu_da_snapshot, eu_da_status = load_eu_day_ahead_snapshot()

    if selected_tab == "Vedelkütused":
        from fuel_views import render as render_fuels
        render_fuels(route, _future_curve_rows(futures_snapshot, "brent"))
        return

    if route == "home":
        c1, c2 = st.columns([4, 1])
        with c1:
            st.subheader("Kiirülevaade")
            st.caption(f"Balti riigid ja Soome · {datetime.now(TALLINN):%d.%m.%Y kell %H:%M} Eesti aja järgi · vaade uueneb iga minut")
        with c2:
            if st.button("Värskenda", use_container_width=True):
                st.rerun()
    else:
        with st.sidebar:
            st.button("Värskenda", use_container_width=True)











    now_local = datetime.now(TALLINN)
    today = now_local.date()
    tomorrow = today + timedelta(days=1)
    if route not in {"home", "spot", "kaart", "ajalugu", "kuud", "forward"}:
        st.caption(f"Vaate aeg: **{now_local:%d.%m.%Y %H:%M:%S}** Europe/Tallinn · automaatne värskendus iga 15 minuti järel")
    if route in {"ngp", "gaasivordlus", "gaasikuud", "gaasiajalugu", "hoidlad", "ttf"}:
        render_gas_page(route)
        return
    if route in {"spot", "kaart", "ajalugu", "kuud", "forward"}:
        # Run the price view independently of system and fuel data.
        render_price_page(route, futures_snapshot, eu_da_snapshot, eu_da_status)
        return

    focus = st.container()
    if route != "home":
        st.divider()
        st.markdown("## Turu kiirülevaade")
    entsoe_key = secret("ENTSOE_API_KEY")
    agsi_key = secret("GIE_AGSI_API_KEY")
    pending = []
    refresh = dashboard_refresh()

    def source(name, loader, *args, interval=900):
        def missing(loading):
            message = "Andmeid uuendatakse" if loading else "Andmete laadimine ebaõnnestus"
            return pd.DataFrame(), SourceStatus(name, False, now_local.isoformat(), "", error=message)
        return refresh.read(name, loader, args, missing, pending, interval=interval)

    baltic_system_snapshot, _ = load_baltic_system_snapshot()
    prices, price_status = source("Elering hinnad", load_short_prices)
    price_from_snapshot = prices.empty
    if price_from_snapshot:
        saved_prices, saved_status = load_price_snapshot(baltic_system_snapshot.get("elering_day_ahead", {}), today)
        if not saved_prices.empty:
            prices, price_status = saved_prices, saved_status
        else:
            price_from_snapshot = False
    prices = published_day_ahead_prices(prices, now_local)
    overview_history, _ = refresh.read(
        "Elering aasta hinnad", load_electricity_price_history,
        (today.timetuple().tm_yday + 1, today.isoformat()),
        lambda _: (pd.DataFrame(), []), pending, interval=3600,
    )
    system_df, system_status = source("Elering süsteem", load_system, interval=120)
    storage_df, storage_status = source("GIE AGSI+", load_storage, agsi_key)
    entsoe_generation_results = {r: source(f"ENTSO-E A75 {r}", load_entsoe_generation, entsoe_key, r, interval=180) for r in DASHBOARD_REGIONS}
    entsoe_load_results = {r: source(f"ENTSO-E A65 {r}", load_entsoe_load, entsoe_key, r, interval=180) for r in DASHBOARD_REGIONS}
    entsoe_flows, entsoe_flow_statuses = refresh.read(
        "ENTSO-E Eesti piirivood", load_entsoe_flows, (entsoe_key,), lambda _: (pd.DataFrame(), []), pending,
    )
    entsoe_baltic_flows, entsoe_baltic_flow_statuses = pd.DataFrame(), []
    if selected_tab == "🏭 Baltikumi süsteem":
        entsoe_baltic_flows, entsoe_baltic_flow_statuses = refresh.read(
            "ENTSO-E Balti piirivood", load_entsoe_baltic_flows, (entsoe_key,), lambda _: (pd.DataFrame(), []), pending,
        )
    brent_df, brent_status = source("EIA Brent", load_brent, interval=3600)
    eua_df, eua_status = source("EEX EUA", load_eua, interval=3600)
    ngp_current_results = {a: source(f"EEX NGP {a}", load_ngp_current, a) for a in ["TTF", "LVA-EST", "FIN", "LTU"]}

    litgrid_capacity = {"Tuul": 2687, "Päike": 3807}
    litgrid_date = datetime(2026, 10, 7).date()
    use_litgrid = litgrid_date.year == today.year and litgrid_date <= today
    installed_capacities = {
        r: refresh.read(f"Installeeritud võimsus {r}", load_installed_capacity, (r, today.year, entsoe_key),
                        lambda _: {}, pending, interval=86400, revision=(today.year,))
        for r in DASHBOARD_REGIONS if r != "LT" or not use_litgrid
    }
    transfer_references = {
        (origin, target): refresh.read(
            f"Võrdlusvõimsus {origin}–{target}", load_comparison_capacity,
            (target, today.year, entsoe_key, origin), lambda _: None, pending, interval=86400, revision=(today.year,),
        )
        for origin, target in [("EE", "LV"), ("LV", "EE")]
    }
    if pending:
        st.caption("Andmeid uuendatakse taustal. Näidud lisanduvad päringute lõppedes.")
    if price_from_snapshot:
        st.caption(f"Elektrihinnad: viimane Eleringi andmekoopia, kogutud {pd.Timestamp(price_status.fetched_at).tz_convert(TALLINN):%d.%m.%Y %H:%M}.")

    direct_power = {}
    if route == "home":
        for provider in ("Statnett", "Fingrid", "AST"):
            direct_power[provider] = refresh.read(
                "TSO " + provider, fetch_tso, (provider,),
                lambda loading: ({}, "laadimisel" if loading else "ühenduse tõrge"),
                pending, interval={"Fingrid": 60, "Statnett": 60, "AST": 3600}[provider])

    watching = False

    @st.fragment(run_every=2 if pending else (60 if route == "home" else 900))
    def watch_refresh():
        # The fragment also runs once during the main render.
        if watching and (not pending or any(job.done() for job in pending)):
            st.rerun()

    watch_refresh()
    watching = True

    # ---------- NORMALISEERITUD FUNDAMENTAALID ----------
    # Build all headline values immediately after source fetches, before any UI uses them.
    ngp_current: dict[str, float | None] = {area: None for area in ["TTF", "LVA-EST", "FIN", "LTU"]}
    for _area, (_ngp_df, _ngp_status) in ngp_current_results.items():
        if _ngp_df is None or _ngp_df.empty:
            continue
        _ngp_x = _ngp_df.copy()
        if "delivery_date" in _ngp_x.columns:
            _ngp_x["delivery_date"] = pd.to_datetime(_ngp_x["delivery_date"], errors="coerce").dt.date
        if "price_eur_mwh" in _ngp_x.columns:
            _ngp_x["price_eur_mwh"] = pd.to_numeric(_ngp_x["price_eur_mwh"], errors="coerce")
            _ngp_x = _ngp_x.dropna(subset=["price_eur_mwh"])
        if _ngp_x.empty or "price_eur_mwh" not in _ngp_x.columns:
            continue

        # Strict current-day policy: D KPI may only use today's delivery row.
        # D+1/D+2 must never silently replace today's gas price.
        if "delivery_date" in _ngp_x.columns:
            _today = now_local.date()
            _today_rows = _ngp_x[_ngp_x["delivery_date"] == _today]
            if _today_rows.empty:
                continue
            _row = _today_rows.iloc[-1]
            ngp_current[_area] = float(_row["price_eur_mwh"])

    brent_latest = None
    if brent_df is not None and not brent_df.empty and "price_usd_bbl" in brent_df.columns:
        _brent_vals = pd.to_numeric(brent_df["price_usd_bbl"], errors="coerce").dropna()
        if not _brent_vals.empty:
            brent_latest = float(_brent_vals.iloc[-1])

    eua_latest = None
    if eua_df is not None and not eua_df.empty and "price_eur_tco2" in eua_df.columns:
        _eua_vals = pd.to_numeric(eua_df["price_eur_tco2"], errors="coerce").dropna()
        if not _eua_vals.empty:
            eua_latest = float(_eua_vals.iloc[-1])


    # ---------- BALTICPULSE SOURCE-INTEGRITY STANDARD ----------
    # Current/headline values are displayable only when their source state is acceptable.
    source_health: dict[str, SourceHealth] = {}

    _price_obs = None
    if not prices.empty and "time_utc" in prices.columns:
        _pvals = pd.to_datetime(prices["time_utc"], utc=True, errors="coerce").dropna()
        _past = _pvals[_pvals <= pd.Timestamp.now(tz="UTC")]
        _price_obs = _past.max() if not _past.empty else None
    source_health["Elering prices"] = assess_source(
        "Elering hinnad",
        has_data=not prices.empty,
        direct_ok=bool(getattr(price_status, "ok", False)),
        observed_at=_price_obs,
        max_age_minutes=120,
        mode="snapshot" if price_from_snapshot else "direct",
        checked_at=getattr(price_status, "fetched_at", None),
        detail=getattr(price_status, "error", None) or "",
    )

    _sys_obs = None
    if not system_df.empty and "time_utc" in system_df.columns:
        _svals = pd.to_datetime(system_df["time_utc"], utc=True, errors="coerce").dropna()
        if not _svals.empty:
            _sys_obs = _svals.max()
    source_health["Elering system"] = assess_source(
        "Elering süsteem",
        has_data=not system_df.empty,
        direct_ok=bool(getattr(system_status, "ok", False)),
        observed_at=_sys_obs,
        max_age_minutes=20,
        mode="direct",
        checked_at=getattr(system_status, "fetched_at", None),
        detail=getattr(system_status, "error", None) or "",
    )

    # Strictly mask stale/failed primary current values.
    if not source_health["Elering system"].displayable:
        prod = None
        cons = None
        prod_time = None
        cons_time = None

    # Current NGP is direct-only and must contain today's delivery date.
    for _area in ["TTF", "LVA-EST", "FIN", "LTU"]:
        _df_ngp, _st_ngp = ngp_current_results.get(_area, (pd.DataFrame(), None))
        _has_today = ngp_current.get(_area) is not None
        source_health[f"EEX NGP {_area}"] = assess_source(
            f"EEX NGP {_area}",
            has_data=_has_today,
            direct_ok=bool(getattr(_st_ngp, "ok", False)),
            observed_at=pd.Timestamp.now(tz="UTC") if _has_today else None,
            max_age_minutes=60,
            mode="direct",
            checked_at=getattr(_st_ngp, "fetched_at", None),
            detail=(getattr(_st_ngp, "error", None) or ("tänase gas day rida puudub" if not _has_today else "")),
        )
        ngp_current[_area] = mask_source(ngp_current.get(_area), source_health[f"EEX NGP {_area}"])

    _brent_obs = brent_df["date"].max() if not brent_df.empty and "date" in brent_df.columns else None
    _brent_recent = brent_spot_is_recent(_brent_obs, today)
    source_health["Brent"] = assess_source(
        "U.S. EIA Brent spot",
        has_data=brent_latest is not None,
        direct_ok=bool(getattr(brent_status, "ok", False)),
        observed_at=_brent_obs,
        max_age_minutes=4 * 24 * 60,
        mode="direct",
        checked_at=getattr(brent_status, "fetched_at", None),
        detail=getattr(brent_status, "error", None) or ("viimane EIA spot-hind on aegunud" if not _brent_recent else ""),
    )
    # A daily EIA observation can remain the last published spot price while
    # the source is closed or delayed. Show it only as a dated historical value.

    _eua_obs = eua_df["date"].max() if not eua_df.empty and "date" in eua_df.columns else None
    source_health["EUA"] = assess_source(
        "EEX EUA oksjon",
        has_data=eua_latest is not None,
        direct_ok=bool(getattr(eua_status, "ok", False)),
        observed_at=_eua_obs,
        max_age_minutes=10 * 24 * 60,
        mode="direct",
        checked_at=getattr(eua_status, "fetched_at", None),
        detail=getattr(eua_status, "error", None) or "",
    )
    eua_latest = mask_source(eua_latest, source_health["EUA"])

    # Snapshot-based sources are explicitly NOT direct connections.
    _fut_observed = [
        pd.to_datetime((futures_snapshot.get(k, {}) or {}).get("observed_at"), utc=True, errors="coerce")
        for k in ("power", "gas", "brent")
    ] if isinstance(futures_snapshot, dict) else []
    _fut_observed = [ts for ts in _fut_observed if pd.notna(ts)]
    source_health["Futures snapshot"] = assess_source(
        "Futuurid (Euronext/ICE)",
        has_data=bool(futures_snapshot and any((futures_snapshot.get(k, {}) or {}).get("curve") for k in ("power","gas","brent"))),
        direct_ok=False,
        observed_at=max(_fut_observed) if _fut_observed else None,
        max_age_minutes=36 * 60,
        mode="snapshot",
        detail="GitHub Actions snapshot; Streamlitil puudub otseühendus börsiga",
    )

    _map_updated = _snapshot_updated_at(eu_da_snapshot)
    source_health["Day-ahead map snapshot"] = assess_source(
        "ENTSO-E EL hinnakaart",
        has_data=bool((eu_da_snapshot or {}).get("days")),
        direct_ok=False,
        observed_at=_map_updated,
        max_age_minutes=24 * 60,
        mode="snapshot",
        detail="GitHub Actions A44 snapshot; Streamlitil puudub otseühendus ENTSO-E kaardipäringuga",
    )

    # ---------- NORMALISEERITUD HETKESEIS ----------
    price_daily = pd.DataFrame()
    current_prices: dict[str, float | None] = {r: None for r in REGIONS}
    if not prices.empty:
        p = prices.copy()
        p["local_date"] = p["time_local"].dt.date
        price_daily = p.groupby(["local_date", "region"], as_index=False)["price"].agg(mean="mean", min="min", max="max")
        now_ts = pd.Timestamp(now_local)
        for region in REGIONS:
            rp = p[p["region"] == region].sort_values("time_local").copy()
            if rp.empty:
                continue
            diffs = rp["time_local"].diff().dropna().dt.total_seconds() / 60
            step_min = float(diffs[diffs > 0].median()) if not diffs[diffs > 0].empty else 60.0
            active = rp[(rp["time_local"] <= now_ts) & (now_ts < rp["time_local"] + pd.to_timedelta(step_min, unit="m"))]
            if not active.empty:
                current_prices[region] = float(active.iloc[-1]["price"])

    # Apply source-integrity gate to live spot KPIs.
    if not source_health["Elering prices"].displayable:
        current_prices = {r: None for r in REGIONS}

    last_sys = pd.DataFrame()
    if not system_df.empty:
        val_cols = [c for c in ["production_mw", "consumption_mw"] if c in system_df.columns]
        if val_cols:
            last_sys = system_df.dropna(subset=val_cols, how="all").tail(1)
    elering_sys_time = last_sys["time_utc"].iloc[0] if not last_sys.empty and "time_utc" in last_sys else None
    # Source-integrity standard: stale Elering current values are not shown as current KPIs.
    prod = last_sys["production_mw"].iloc[0] if not last_sys.empty and "production_mw" in last_sys and pd.notna(last_sys["production_mw"].iloc[0]) else None
    cons = last_sys["consumption_mw"].iloc[0] if not last_sys.empty and "consumption_mw" in last_sys and pd.notna(last_sys["consumption_mw"].iloc[0]) else None
    prod_source = "Elering" if prod is not None else None
    cons_source = "Elering" if cons is not None else None
    prod_time = elering_sys_time if prod is not None else None
    cons_time = elering_sys_time if cons is not None else None
    elering_system_stale = (age_minutes(elering_sys_time) or 0) > 15 if elering_sys_time is not None else False

    # Elering-only policy for the primary production and consumption KPIs.
    # ENTSO-E remains a separate comparison/source-detail view and never fills these KPIs.

    # Primary system timestamp comes only from Elering observations.
    _sys_times = [pd.Timestamp(t) for t in [prod_time, cons_time] if t is not None and not pd.isna(t)]
    sys_time = min(_sys_times) if _sys_times else None

    # Latest ENTSO-E cross-border net flows from Estonia's perspective.
    # Positive = net export from Estonia, negative = net import into Estonia.
    latest_border_flows: dict[str, float | None] = {"EE–FI": None, "EE–LV": None}
    latest_border_flow_time: dict[str, pd.Timestamp | None] = {"EE–FI": None, "EE–LV": None}
    if not entsoe_flows.empty:
        for border in latest_border_flows:
            b = entsoe_flows[entsoe_flows["border"] == border].copy()
            if not b.empty:
                # Sum directional observations only within the same latest timestamp.
                latest_t = b["time_utc"].max()
                bx = b[b["time_utc"] == latest_t]
                if not bx.empty and is_fresh(latest_t, 120):
                    latest_border_flows[border] = float(pd.to_numeric(bx["signed_mw"], errors="coerce").sum())
                    latest_border_flow_time[border] = pd.Timestamp(latest_t)

    # Baltic system values: direct ENTSO-E first, GitHub snapshot second.
    renewable_names = {"Biomass","Geothermal","Hydro Run-of-river and poundage","Hydro Water Reservoir","Marine","Other renewable","Solar","Wind Offshore","Wind Onshore"}

    def nearest(df, time_col, value_col, target, tolerance="90min"):
        if df is None or df.empty or time_col not in df or value_col not in df: return None
        x = df[[time_col,value_col]].dropna().copy()
        if x.empty: return None
        x[time_col] = pd.to_datetime(x[time_col], utc=True, errors="coerce")
        x = x.dropna().sort_values(time_col)
        if x.empty: return None
        delta = (x[time_col] - target).abs()
        i = delta.idxmin()
        if delta.loc[i] > pd.Timedelta(tolerance): return None
        return float(x.loc[i,value_col])

    def make_snapshot(region):
        gdf, gst = entsoe_generation_results.get(region, (pd.DataFrame(), None))
        ldf, lst = entsoe_load_results.get(region, (pd.DataFrame(), None))
        _snapshot_fresh = _snapshot_is_fresh(baltic_system_snapshot, 60)
        out = {"production_mw":None,"consumption_mw":None,"renewable_mw":None,"renewable_share":None,
               "generation_time":None,"load_time":None,"generation_status":gst,"load_status":lst,
               "previous_24h":{},"source":"ENTSO-E direct"}

        if not gdf.empty:
            gx = gdf.dropna(subset=["generation_mw"]).copy()
            if not gx.empty:
                gt = gx["time_utc"].max()
                latest = gx[gx["time_utc"] == gt]
                total = pd.to_numeric(latest["generation_mw"], errors="coerce").sum(min_count=1)
                ren = pd.to_numeric(latest[latest["technology"].isin(renewable_names)]["generation_mw"], errors="coerce").sum(min_count=1)
                out["generation_time"] = pd.Timestamp(gt)
                out["production_mw"] = float(total) if pd.notna(total) else None
                out["renewable_mw"] = float(ren) if pd.notna(ren) else None
                out["renewable_share"] = float(100*ren/total) if pd.notna(total) and total>0 and pd.notna(ren) else None
                total_ts = gx.groupby("time_utc",as_index=False)["generation_mw"].sum().rename(columns={"generation_mw":"production_mw"})
                ren_ts = gx[gx["technology"].isin(renewable_names)].groupby("time_utc",as_index=False)["generation_mw"].sum().rename(columns={"generation_mw":"renewable_mw"})
                merged = total_ts.merge(ren_ts,on="time_utc",how="left")
                merged["renewable_mw"] = merged["renewable_mw"].fillna(0)
                merged["renewable_share"] = (merged["renewable_mw"]/merged["production_mw"]*100).where(merged["production_mw"]>0)
                target = pd.Timestamp(gt)-pd.Timedelta(hours=24)
                for fld in ["production_mw","renewable_mw","renewable_share"]:
                    out["previous_24h"][fld] = nearest(merged,"time_utc",fld,target)

        if not ldf.empty:
            lx = ldf.dropna(subset=["load_mw"]).sort_values("time_utc")
            if not lx.empty:
                row = lx.iloc[-1]
                out["consumption_mw"] = float(row["load_mw"])
                out["load_time"] = pd.Timestamp(row["time_utc"])
                out["previous_24h"]["consumption_mw"] = nearest(lx,"time_utc","load_mw",pd.Timestamp(row["time_utc"])-pd.Timedelta(hours=24))

        snap = snapshot_region(baltic_system_snapshot, region)
        cur = snap.get("current", {})
        prev = snap.get("previous_24h", {})
        used = False
        for fld in ["production_mw","consumption_mw","renewable_mw","renewable_share"]:
            if out[fld] is None and cur.get(fld) is not None:
                out[fld] = cur.get(fld); used = True
            if out["previous_24h"].get(fld) is None and prev.get(fld) is not None:
                out["previous_24h"][fld] = prev.get(fld)
        if out["generation_time"] is None and cur.get("generation_time"):
            out["generation_time"] = pd.to_datetime(cur["generation_time"], utc=True, errors="coerce")
        if out["load_time"] is None and cur.get("load_time"):
            out["load_time"] = pd.to_datetime(cur["load_time"], utc=True, errors="coerce")
        if used:
            out["source"] = "ENTSO-E GitHub snapshot"

        _gen_direct_ok = bool(getattr(gst, "ok", False))
        _load_direct_ok = bool(getattr(lst, "ok", False))
        _gen_age_ok = out["generation_time"] is not None and is_fresh(out["generation_time"], 180)
        _load_age_ok = out["load_time"] is not None and is_fresh(out["load_time"], 180)

        if out.get("source") == "ENTSO-E GitHub snapshot" and not _snapshot_fresh:
            out["production_mw"] = None
            out["consumption_mw"] = None
            out["renewable_mw"] = None
            out["renewable_share"] = None
            out["source"] = "STALE GitHub snapshot — not displayed"
        else:
            if not _gen_age_ok:
                out["production_mw"] = None
                out["renewable_mw"] = None
                out["renewable_share"] = None
            if not _load_age_ok:
                out["consumption_mw"] = None

        # Explicit connection mode used by UI.
        if _gen_direct_ok or _load_direct_ok:
            out["connection_mode"] = "LIVE"
        elif out.get("source") == "ENTSO-E GitHub snapshot":
            out["connection_mode"] = "SNAPSHOT"
        elif "STALE" in str(out.get("source")):
            out["connection_mode"] = "STALE"
        else:
            out["connection_mode"] = "UNAVAILABLE"
        return out

    baltic_snapshots = {r: make_snapshot(r) for r in DASHBOARD_REGIONS}

    # Estonia: Elering actual is primary. If Elering is temporarily unavailable,
    # retain validated ENTSO-E / GitHub snapshot values instead of overwriting them with None.
    _ee_used_elering_prod = prod is not None and source_health["Elering system"].displayable
    _ee_used_elering_cons = cons is not None and source_health["Elering system"].displayable

    if prod is not None:
        baltic_snapshots["EE"]["production_mw"] = float(prod)
        if prod_time is not None:
            baltic_snapshots["EE"]["generation_time"] = pd.Timestamp(prod_time)

    if cons is not None:
        baltic_snapshots["EE"]["consumption_mw"] = float(cons)
        if cons_time is not None:
            baltic_snapshots["EE"]["load_time"] = pd.Timestamp(cons_time)

    if _ee_used_elering_prod or _ee_used_elering_cons:
        if _ee_used_elering_prod and _ee_used_elering_cons:
            baltic_snapshots["EE"]["source"] = "Elering actual + ENTSO-E renewables"
        else:
            baltic_snapshots["EE"]["source"] = "Elering partial actual + ENTSO-E fallback"
    else:
        # make_snapshot() has already resolved direct ENTSO-E first and GitHub snapshot second.
        baltic_snapshots["EE"]["source"] = (
            baltic_snapshots["EE"].get("source")
            or "ENTSO-E / GitHub snapshot fallback"
        )
    if not system_df.empty:
        sx = system_df.copy()
        sx["time_utc"] = pd.to_datetime(sx["time_utc"], utc=True, errors="coerce")
        if prod_time is not None:
            baltic_snapshots["EE"]["previous_24h"]["production_mw"] = nearest(sx,"time_utc","production_mw",pd.Timestamp(prod_time).tz_convert("UTC")-pd.Timedelta(hours=24))
        if cons_time is not None:
            baltic_snapshots["EE"]["previous_24h"]["consumption_mw"] = nearest(sx,"time_utc","consumption_mw",pd.Timestamp(cons_time).tz_convert("UTC")-pd.Timedelta(hours=24))


    country_meta = {"EE": ("🇪🇪", "Eesti"), "LV": ("🇱🇻", "Läti"), "LT": ("🇱🇹", "Leedu"), "FI": ("🇫🇮", "Soome")}
    if route == "home":
        caps = dict(installed_capacities)
        if use_litgrid:
            caps["LT"] = litgrid_capacity
        live_rows = overview_power(baltic_snapshots, baltic_system_snapshot, system_df,
                                   entsoe_generation_results, entsoe_load_results, now_local,
                                   [data for data, _ in direct_power.values()])
        render_quick_overview(now_local, country_meta, live_rows, caps,
                              entsoe_generation_results, current_prices, ngp_current, prices, overview_history)
        with st.expander("Otseühendused · Statnett, Fingrid ja AST"):
            for provider, (data, error) in direct_power.items():
                st.write(provider + " · " + (error or ", ".join(sorted(data))))
        return

    for region in DASHBOARD_REGIONS:
        flag, name = country_meta[region]
        snap = baltic_snapshots.get(region, {"production_mw": None, "consumption_mw": None, "renewable_mw": None, "renewable_share": None, "generation_time": None, "load_time": None, "previous_24h": {}, "source": "andmed puuduvad"})
        prev = snap.get("previous_24h", {}) or {}
        st.markdown(f"**{flag} {name}**")
        sys_cols = st.columns(4)
        sys_cols[0].metric(f"{flag} Tootmine", f"{snap['production_mw']:.0f} MW" if snap['production_mw'] is not None else "—",
                           delta=delta_text(snap.get("production_mw"),prev.get("production_mw")),
                           help=f"Allikas: {snap.get('source')}. Võrdlus sama ajaga 24 tundi tagasi.")
        demand_value, demand_caption = demand_record_display(snap["consumption_mw"], region)
        sys_cols[1].metric(f"{flag} Tarbimine", demand_value,
                           delta=delta_text(snap.get("consumption_mw"),prev.get("consumption_mw")),
                           help=f"Allikas: {snap.get('source')}. Võrdlus sama ajaga 24 tundi tagasi.")
        sys_cols[1].caption(demand_caption)
        with sys_cols[1].expander("Tarbimisrekordi selgitus"):
            st.caption(DEMAND_RECORDS.get(region, {}).get("note", "Rekord kinnitamata."))
            if region == "LV":
                st.caption("Täiendav allikas: [IAEA, 2007, lk 48](https://www-pub.iaea.org/MTCD/Publications/PDF/te_1541_web.pdf). "
                           "Erinevuse ja võrreldava kõigi aegade rekordi kinnitamiseks on vajalik AST-i selgitus.")
        sys_cols[2].metric(f"{flag} Taastuvtootmine", f"{snap['renewable_mw']:.0f} MW" if snap['renewable_mw'] is not None else "—",
                           delta=delta_text(snap.get("renewable_mw"),prev.get("renewable_mw")),
                           help="ENTSO-E A75; vajadusel viimane edukas GitHub Actionsi snapshot.")
        sys_cols[3].metric(f"{flag} Taastuvate osakaal", f"{snap['renewable_share']:.1f}%" if snap['renewable_share'] is not None else "—",
                           delta=delta_text(snap.get("renewable_share"),prev.get("renewable_share")),
                           help="Suhteline muutus võrreldes sama ajaga 24 tundi tagasi.")
        weather_cols = st.columns(2)
        generation_frame = entsoe_generation_results.get(region, (pd.DataFrame(), None))[0]
        for column, label, technologies in (
            (weather_cols[0], "Tuul", ("Wind Onshore", "Wind Offshore")),
            (weather_cols[1], "Päike", ("Solar",)),
        ):
            actual_mw, observed_at = latest_weather_generation(
                generation_frame, technologies, pd.Timestamp.now(tz="UTC"))
            if region == "LT" and use_litgrid:
                installed_mw = litgrid_capacity[label]
                capacity_source = "[Litgrid](https://www.litgrid.eu/sistema/elektros-energetikos-sistema/irengtoji-galia)"
                capacity_date = litgrid_date.strftime("%d.%m.%Y")
            else:
                installed_mw = installed_capacities[region].get(label)
                capacity_source = "[ENTSO-E A68](https://transparency.entsoe.eu/)"
                capacity_date = f"01.01.{today.year}"
                if region == "EE" and installed_mw is None:
                    # Grid-connected capacity published by Elering for the start of 2025.
                    installed_mw = {"Tuul": 695, "Päike": 1210}[label]
                    capacity_source = "[Elering, varuallikas](https://www.elering.ee/elektri-tarbimine-ja-tootmine)"
                    capacity_date = "01.01.2025"
            current_text = f"{actual_mw:.0f}" if actual_mw is not None else "—"
            installed_text = f"{installed_mw:.0f}" if installed_mw is not None else "—"
            column.metric(f"{flag} {label}", f"{current_text} MW ({installed_text} MW)",
                          help="Tegelik tootmine (ENTSO-E A75). Sulgudes installeeritud võimsus.")
            observed_text = observed_at.tz_convert(TALLINN).strftime("%d.%m %H:%M") if observed_at is not None else "andmed puuduvad"
            column.caption(f"Toodang {observed_text} · installeeritud {capacity_date} · {capacity_source}")
        st.caption("Sulgudes installeeritud võimsus. — tähendab, et vastav andmeallikas ei andnud väärtust.")

        _mode = snap.get("connection_mode", "LIVE" if "Elering" in str(snap.get("source")) else "UNAVAILABLE")
        if _mode == "SNAPSHOT":
            st.warning(f"{flag} {name}: otseühendus puudub — kasutatakse värsket ametliku ENTSO-E GitHub snapshot'i. Allikas: {snap.get('source')}.")
        elif _mode == "STALE":
            st.error(f"{flag} {name}: snapshot on vananenud; väärtusi ei kuvata.")
        elif _mode == "UNAVAILABLE":
            st.error(f"{flag} {name}: värske valideeritud andmeallikas puudub.")
        ages = [age_minutes(t) for t in [snap.get("generation_time"), snap.get("load_time")] if t is not None]
        if ages and max(ages) > 180:
            st.warning(f"{flag} {name}: allika viimane tegelik vaatlus on üle 3 tunni vana. Vananenud väärtust KPI-na ei kuvata.")


    market_cols = st.columns(3)
    market_cols[0].metric("🇪🇪 spot — käimasolev MTU", f"{current_prices['EE']:.1f} €/MWh" if current_prices["EE"] is not None else "—")
    market_cols[1].metric("🇫🇮 spot — käimasolev MTU", f"{current_prices['FI']:.1f} €/MWh" if current_prices["FI"] is not None else "—")
    spread = None
    if current_prices["EE"] is not None and current_prices["FI"] is not None:
        spread = current_prices["EE"] - current_prices["FI"]
    market_cols[2].metric("🇪🇪–🇫🇮 hinnavahe", f"{spread:+.1f} €/MWh" if spread is not None else "—")

    flow1, flow2 = st.columns(2)

    _ee_fi_flow = latest_border_flows.get("EE–FI")
    _ee_lv_flow = latest_border_flows.get("EE–LV")

    _ee_fi_label = (
        "—" if _ee_fi_flow is None
        else f"{abs(float(_ee_fi_flow)):.0f} MW "
             + ("eksport" if float(_ee_fi_flow) > 0 else "import" if float(_ee_fi_flow) < 0 else "tasakaalus")
    )
    _ee_lv_label = (
        "—" if _ee_lv_flow is None
        else f"{abs(float(_ee_lv_flow)):.0f} MW "
             + ("eksport" if float(_ee_lv_flow) > 0 else "import" if float(_ee_lv_flow) < 0 else "tasakaalus")
    )

    _lv_direction = ("EE", "LV") if _ee_lv_flow is not None and _ee_lv_flow > 0 else ("LV", "EE")
    _lv_reference = transfer_references.get(_lv_direction)
    flow1.metric(
        "🇪🇪–🇫🇮 füüsiline netovoog",
        _ee_fi_label + " (1000 MW)",
        delta=(f"{fmt_age(latest_border_flow_time['EE–FI'])} vana" if latest_border_flow_time.get("EE–FI") is not None else None),
        delta_color="off",
        help="ENTSO-E A11. Positiivne märk tähendab Eesti netoeksporti; negatiivne Eesti netoimporti.",
    )
    flow2.metric(
        "🇪🇪–🇱🇻 füüsiline netovoog",
        _ee_lv_label + " (" + (f"{_lv_reference:.0f} MW" if _lv_reference is not None else "— MW") + ")",
        delta=(f"{fmt_age(latest_border_flow_time['EE–LV'])} vana" if latest_border_flow_time.get("EE–LV") is not None else None),
        delta_color="off",
        help="ENTSO-E A11. Positiivne märk tähendab Eesti netoeksporti; negatiivne Eesti netoimporti.",
    )

    st.caption(f"Sulgudes EE–FI nimivõimsus 1000 MW (EstLink 1 + 2); EE–LV näitab voo suuna {today.year}. a aastaplaanis avaldatud suurimat ülekandevõimsust. Päevane turuvõimsus võib olla väiksem.")
    st.markdown("[EstLinki nimivõimsus](https://www.elering.ee/estlink-2) · [ENTSO-E võimsusandmed](https://transparency.entsoe.eu/)")
    st.markdown("#### Piiriülesed füüsilised vood")
    flow_rows = []
    for border, flow in latest_border_flows.items():
        flow_rows.append({
            "Piir": flag_label(border),
            "Füüsiline netovoog MW": abs(flow) if flow is not None else None,
            "Võrdlusvõimsus MW": 1000 if border == "EE–FI" else transfer_references.get(("EE", "LV") if flow is not None and flow > 0 else ("LV", "EE")),
            "Voo suund": "🇪🇪 eksport" if flow is not None and flow > 0 else "🇪🇪 import" if flow is not None and flow < 0 else "—",
        })
    st.dataframe(pd.DataFrame(flow_rows), hide_index=True, use_container_width=True,
                 column_config={"Füüsiline netovoog MW": st.column_config.NumberColumn(format="%.0f")})
    source_link("entsoe_tp", note="A11 actual physical flow")

    st.markdown("#### Turu põhifundamentaalid")
    f1, f2, f3, f4 = st.columns(4)
    f1.metric("🇳🇱 TTF NGP — D", f"{ngp_current['TTF']:.1f} €/MWh" if ngp_current.get("TTF") is not None else "—", help="EEX current NGP; EEX uuendab faili iga 15 minuti järel D/D+1/D+2 jaoks.")
    f2.metric("🇪🇪🇱🇻 Eesti–Läti gaas (LVA–EST) — D", f"{ngp_current['LVA-EST']:.1f} €/MWh" if ngp_current.get("LVA-EST") is not None else "—", help="EEX LVA-EST Neutral Gas Price, current gas day.")
    f3.metric("🇫🇮 Soome gaas (FIN NGP) — D", f"{ngp_current['FIN']:.1f} €/MWh" if ngp_current.get("FIN") is not None else "—", help="EEX FIN Neutral Gas Price, current gas day.")
    f4.metric("🇱🇹 Leedu gaas (LTU NGP) — D", f"{ngp_current['LTU']:.1f} €/MWh" if ngp_current.get("LTU") is not None else "—", help="EEX LTU Neutral Gas Price, current gas day.")
    f5, f6, f7 = st.columns(3)
    f5.metric("🌍 Brent — viimane EIA spot", f"{brent_latest:.1f} $/bbl" if brent_latest is not None else "—", help="EIA viimane avaldatud päevahind; kuupäev ja värskus on näidatud allpool. ICE futuur on eraldi instrument.")
    st.caption(f"Brent spot vaatlus: {pd.Timestamp(_brent_obs).strftime('%d.%m.%Y') if pd.notna(_brent_obs) else 'puudub'} · "
               + ("viimane avaldatud päevahind" if _brent_recent else "vanem päevahind; ei ole tänane turuhind" if brent_latest is not None else "hind puudub"))
    f6.metric("EUA — EEX oksjon", f"{eua_latest:.2f} €/tCO₂" if eua_latest is not None else "—", help="EEX EUA primaaroksjoni viimane clearing price. See ei ole secondary-market intraday hind.")
    _brent_future = _future_key_rows(futures_snapshot, "brent")
    _front_brent = _brent_future.iloc[0] if not _brent_future.empty else None
    f7.metric("🛢️ ICE Brent futuur — viimane", f"{float(_front_brent['last']):.2f} $/bbl" if _front_brent is not None and pd.notna(_front_brent.get('last')) else "—",
              help=f"Leping: {_front_brent['contract'] if _front_brent is not None else 'puudub'}. Viimane edukas börsiandmete kogumine: {futures_snapshot.get('brent', {}).get('observed_at') or 'aeg teadmata'}.")
    _brent_future_state = _futures_market_state("brent", futures_snapshot)
    _brent_future_time = _brent_future_state["observed_at"]
    st.caption("ICE Brent futuur: " + (
        f"viimane kogumine {_brent_future_time.tz_convert(TALLINN):%d.%m.%Y %H:%M} · "
        + ("turg suletud · " if _brent_future_state["closed"] else "")
        + "viitega börsiandmed, mitte hetkehind"
        if pd.notna(_brent_future_time) else "kogumise aeg puudub"))
    st.caption("Operatiivne gaas: EEX NGP current files. Brent on EIA päevane spot-seeria ja EUA EEX primaaroksjoni hind.")



    # ---------- 2. TÄNA JA HOMME — GRAAFILINE HINNAPILT ----------
    st.subheader("Täna ja homme — elektrihinnad")
    st.caption("Elering / Nord Pool day-ahead · 15-min või allika tegelik MTU · ainult avaldatud hinnad, prognoos- ega täiteandmeid ei kasutata.")

    if not prices.empty:
        ph = prices.copy()
        ph = ph[(ph["time_local"].dt.date >= today) & (ph["time_local"].dt.date <= tomorrow)]
        if not ph.empty:
            _render_spot_prices(ph, now_local, "overview_today", height=410)

            ee = ph[ph["region"] == "EE"].copy()
            today_ee = ee[ee["time_local"].dt.date == today]
            tomorrow_ee = ee[ee["time_local"].dt.date == tomorrow]
            k1,k2,k3,k4 = st.columns(4)
            k1.metric("🇪🇪 hetkehind", f"{current_prices['EE']:.1f} €/MWh" if current_prices["EE"] is not None else "—")
            k2.metric("🇪🇪 tänane keskmine", f"{today_ee['price'].mean():.1f} €/MWh" if not today_ee.empty else "—")
            if not today_ee.empty:
                k3.metric("🇪🇪 tänane min / max", f"{today_ee['price'].min():.1f} / {today_ee['price'].max():.1f} €/MWh")
            else:
                k3.metric("🇪🇪 tänane min / max", "—")
            k4.metric("🇪🇪 homne keskmine", f"{tomorrow_ee['price'].mean():.1f} €/MWh" if not tomorrow_ee.empty else "Pole veel avaldatud")
        else:
            st.info("Eleringi hinnaliides ei tagastanud tänase ega homse päeva avaldatud hindu.")
    else:
        st.warning(f"Hinnagraafik puudub: {price_status.error or price_status.note or 'Eleringi hinnaliidesest ei tulnud andmeid.'}")

    # ---------- OPERATIONAL ATTENTION RULES ----------
    # These are transparent dashboard heuristics, not regulatory limits or forecasts.
    attention: list[dict[str, str]] = []

    def add_alert(level: str, topic: str, message: str) -> None:
        attention.append({"Tase": level, "Teema": topic, "Tähelepanek": message})

    if spread is not None and abs(spread) >= 50:
        level = "🔴 Kõrge" if abs(spread) >= 100 else "🟠 Tähelepanu"
        add_alert(level, "🇪🇪–🇫🇮 hinnavahe", f"Hetke hinnavahe {spread:+.1f} €/MWh (reegel: |spread| ≥ 50 €/MWh).")

    # GIE AGSI+: alert on low fill or a fast 7-day percentage-point decline, without seasonal forecasting.
    if not storage_df.empty and "scope" in storage_df.columns and "full" in storage_df.columns:
        for scope in ["EU", "LV"]:
            g = storage_df[storage_df["scope"] == scope].copy()
            if g.empty:
                continue
            if "gas_day" in g.columns:
                g = g.dropna(subset=["gas_day", "full"]).sort_values("gas_day")
            else:
                g = g.dropna(subset=["full"])
            if g.empty:
                continue
            latest_fill = float(g.iloc[-1]["full"])
            if latest_fill < 30:
                add_alert("🟠 Tähelepanu", f"{flag_label(scope)} gaasihoidlad", f"Täituvus on {latest_fill:.1f}% (heuristiline reegel: < 30%).")
            if len(g) >= 8:
                seven_days_ago = float(g.iloc[-8]["full"])
                drop_pp = seven_days_ago - latest_fill
                if drop_pp >= 5:
                    add_alert("🟠 Tähelepanu", f"{flag_label(scope)} gaasihoidlad", f"Täituvus langes ~7 päevaga {drop_pp:.1f} protsendipunkti (reegel: ≥ 5 pp).")

    st.markdown("#### ⚠️ Tähelepanu vajavad näitajad")
    if attention:
        attention_df = pd.DataFrame(attention)
        order = {"🔴 Kõrge": 0, "🟠 Tähelepanu": 1}
        attention_df["_order"] = attention_df["Tase"].map(order).fillna(9)
        st.dataframe(attention_df.sort_values("_order").drop(columns="_order"), hide_index=True, use_container_width=True)
        source_links(("elering_prices", "price heuristics"), ("gie_agsi", "storage"))
    elif spread is None or storage_df.empty:
        st.caption("Tähelepanureeglite hindamiseks on osa andmeid puudu.")
    else:
        st.success("Ükski seadistatud operatiivne tähelepanureegel ei ole praegu käivitunud.")
    st.caption("Tähelepanureeglid on läbipaistvad heuristikad olukorrapildi kiirendamiseks, mitte ametlikud häirepiirid ega prognoosid. Lävendid: |🇪🇪–🇫🇮 hinnavahe| 50/100 €/MWh; gaasihoidlad <30% või ~7 päeva langus ≥5 pp.")

    # Daily market table near top: decision-useful and compact.
    st.markdown("#### Tänane ja homne päev-ette hinnapilt")
    if price_daily.empty:
        st.warning("Regionaalsed hinnad pole hetkel saadaval.")
    else:
        rows = []
        for region in REGIONS:
            row = {"Piirkond": flag_label(region)}
            for d, label in [(today, "Täna €/MWh"), (tomorrow, "Homme €/MWh")]:
                x = price_daily[(price_daily["region"] == region) & (price_daily["local_date"] == d)]
                row[label] = float(x.iloc[0]["mean"]) if not x.empty else None
            rows.append(row)
        overview_prices = pd.DataFrame(rows)
        st.dataframe(
            overview_prices,
            hide_index=True,
            use_container_width=True,
            column_config={
                "Täna €/MWh": st.column_config.NumberColumn(format="%.1f"),
                "Homme €/MWh": st.column_config.NumberColumn(format="%.1f"),
            },
        )
        source_link("elering_prices", note="today/tomorrow day-ahead averages")

    # Freshness & source health is a first-class part of the dashboard.
    with st.expander("🔌 Andmeallikate staatus — BalticPulse source-integrity standard", expanded=False):
        st.markdown(
            "**🟢 LIVE** = otseühendus ametliku allikaga ja andmed värsked · "
            "**🟡 SNAPSHOT/MIRROR** = otseühendust Streamlitist ei ole, kuid värske kontrollitud vahendus on olemas · "
            "**🟠 STALE** = andmed on üle allikapõhise värskuspiiri; viimane börsi- või Brent hind kuvatakse ainult koos kogumis- või vaatlusajaga · "
            "**🔴 UNAVAILABLE** = värske valideeritud väärtus puudub."
        )
        st.caption("Reegel: BalticPulse ei genereeri puuduvaid väärtusi, ei interpoleeri hetkenäitajaid ega esita vananenud väärtust kehtiva hetkeinfona.")
        price_age_min = newest_age_minutes(prices, "time_utc")
        sys_age_min = age_minutes(sys_time)
        storage_age_min = newest_age_minutes(storage_df, "gasDayStart", "date")

        left_status, right_status = st.columns(2)

        with left_status:
            render_health_badge(source_health["Elering prices"])
            render_health_badge(source_health["Elering system"])
            render_health_badge(source_health["Day-ahead map snapshot"])
            render_health_badge(source_health["Futures snapshot"])
            st.markdown("---")
            price_has_current = current_prices.get("EE") is not None
            source_badge(
                "Elering hinnad",
                detail=status_detail(
                    price_status,
                    age_text=fmt_age(prices["time_utc"].max()) if not prices.empty and "time_utc" in prices else None,
                    extra=("käimasolev MTU olemas" if price_has_current else "käimasolev MTU puudub"),
                ),
                level=status_level(
                    price_status,
                    has_data=(not prices.empty and price_has_current),
                    age_min=price_age_min,
                    warn_after_min=120,
                ),
            )

            source_badge(
                "Elering süsteem",
                detail=status_detail(system_status, age_text=fmt_age(sys_time)),
                level=status_level(
                    system_status,
                    has_data=not system_df.empty,
                    age_min=sys_age_min,
                    warn_after_min=15,
                ),
            )
            source_badge(
                "GIE AGSI+",
                detail=status_detail(
                    storage_status,
                    age_text=(fmt_age(storage_df["gasDayStart"].max()) if not storage_df.empty and "gasDayStart" in storage_df else None),
                ),
                level=status_level(
                    storage_status,
                    has_data=not storage_df.empty,
                    age_min=storage_age_min,
                    warn_after_min=72 * 60,
                ),
            )

            for region in DASHBOARD_REGIONS:
                gdf, gst = entsoe_generation_results[region]
                ldf, lst = entsoe_load_results[region]
                g_age = newest_age_minutes(gdf, "time_local")
                l_age = newest_age_minutes(ldf, "time_local")

                source_badge(
                    f"{flag_label(region)} ENTSO-E tootmine",
                    detail=status_detail(
                        gst,
                        age_text=(fmt_age(gdf["time_local"].max()) if not gdf.empty and "time_local" in gdf else None),
                    ),
                    level=status_level(gst, has_data=not gdf.empty, age_min=g_age, warn_after_min=120),
                )
                source_badge(
                    f"{flag_label(region)} ENTSO-E tarbimine",
                    detail=status_detail(
                        lst,
                        age_text=(fmt_age(ldf["time_local"].max()) if not ldf.empty and "time_local" in ldf else None),
                    ),
                    level=status_level(lst, has_data=not ldf.empty, age_min=l_age, warn_after_min=120),
                )

        with right_status:
            for _key in ["EEX NGP TTF", "EEX NGP LVA-EST", "EEX NGP FIN", "EEX NGP LTU", "Brent", "EUA"]:
                if _key in source_health:
                    render_health_badge(source_health[_key])
            st.markdown("---")
            for area, (df_ngp, st_ngp) in ngp_current_results.items():
                source_badge(
                    st_ngp.source or f"EEX {area} NGP",
                    detail=status_detail(
                        st_ngp,
                        extra=(f"{len(df_ngp)} väärtust" if not df_ngp.empty else "väärtus puudub"),
                    ),
                    level=status_level(st_ngp, has_data=not df_ngp.empty),
                )

            source_badge(
                brent_status.source or "EIA Brent",
                detail=status_detail(
                    brent_status,
                    age_text=(fmt_age(_brent_obs) if pd.notna(_brent_obs) else None),
                ),
                level=status_level(
                    brent_status,
                    has_data=brent_latest is not None,
                    age_min=age_minutes(_brent_obs),
                    warn_after_min=4 * 24 * 60,
                ),
            )

            source_badge(
                eua_status.source or "EEX EUA",
                detail=status_detail(
                    eua_status,
                    age_text=(fmt_age(eua_df["Date"].max()) if not eua_df.empty and "Date" in eua_df else None),
                ),
                level=status_level(
                    eua_status,
                    has_data=not eua_df.empty,
                    age_min=newest_age_minutes(eua_df, "Date"),
                    warn_after_min=14 * 24 * 60,
                ),
            )

            flow_ok = sum(1 for stx in entsoe_flow_statuses if stx.ok)
            flow_level = "error" if flow_ok == 0 else ("warning" if flow_ok < len(entsoe_flow_statuses) or entsoe_flows.empty else "ok")
            source_badge(
                "ENTSO-E 🇪🇪 füüsilised vood",
                detail=f"{flow_ok}/{len(entsoe_flow_statuses)} päringut OK",
                level=flow_level,
            )

            if selected_tab == "🏭 Baltikumi süsteem":
                baltic_flow_ok = sum(status.ok for status in entsoe_baltic_flow_statuses)
                source_badge(
                    "ENTSO-E Baltikumi füüsilised vood",
                    detail=f"{baltic_flow_ok}/{len(entsoe_baltic_flow_statuses)} päringut OK" if entsoe_baltic_flow_statuses else "Andmeid oodatakse",
                    level="ok" if baltic_flow_ok and baltic_flow_ok == len(entsoe_baltic_flow_statuses) and not entsoe_baltic_flows.empty else "warning",
                )

    with focus:
        if route == "baltikum":
            st.markdown("## 🏭 Baltikumi elektrisüsteem")
            st.caption(
                "Tegelik tootmine, tarbimine ja taastuvtootmine. "
                "Lühivaade kasutab jooksvaid ametlikke allikaid; pikem ajalugu laaditakse nõudmisel."
            )

            system_period = st.segmented_control(
                "Graafiku periood",
                ["48 tundi", "1 nädal", "1 kuu", "1 aasta", "5 aastat"],
                default="48 tundi",
                key="baltic_system_period",
            )
            system_days = _system_history_days(system_period)

            if system_period != "48 tundi":
                st.caption(
                    "Pikema perioodi andmeid ei laadita rakenduse käivitamisel. "
                    "Vajuta allpool valitud riigi vaates nuppu „Laadi periood“."
                )

            st.markdown("### 🇪🇪🇱🇻🇱🇹 Tegelik süsteemipilt")
            st.caption(
                "🇪🇪: Elering actual on primaarne, ENTSO-E actual on fallback/taastuvtootmise allikas. "
                "🇱🇻/🇱🇹: ENTSO-E A75 actual generation ja A65 actual total load. "
                "Puuduvaid perioode ei interpoleerita."
            )

            ee_tab, lv_tab, lt_tab = st.tabs(["🇪🇪 Eesti", "🇱🇻 Läti", "🇱🇹 Leedu"])

            for region, panel in [("EE", ee_tab), ("LV", lv_tab), ("LT", lt_tab)]:
                with panel:
                    flag, name = country_meta[region]
                    snap = baltic_snapshots.get(
                        region,
                        {
                            "production_mw": None,
                            "consumption_mw": None,
                            "renewable_mw": None,
                            "renewable_share": None,
                            "generation_time": None,
                            "load_time": None,
                            "previous_24h": {},
                            "source": "andmed puuduvad",
                        },
                    )
                    prev = snap.get("previous_24h", {}) or {}

                    k = st.columns(4)
                    k[0].metric(
                        "Tootmine",
                        f"{snap['production_mw']:.0f} MW" if snap.get("production_mw") is not None else "—",
                        delta=delta_text(snap.get("production_mw"), prev.get("production_mw")),
                    )
                    k[1].metric(
                        "Tarbimine",
                        f"{snap['consumption_mw']:.0f} MW" if snap.get("consumption_mw") is not None else "—",
                        delta=delta_text(snap.get("consumption_mw"), prev.get("consumption_mw")),
                    )
                    k[2].metric(
                        "Taastuvtootmine",
                        f"{snap['renewable_mw']:.0f} MW" if snap.get("renewable_mw") is not None else "—",
                        delta=delta_text(snap.get("renewable_mw"), prev.get("renewable_mw")),
                    )
                    k[3].metric(
                        "Taastuvate osakaal",
                        f"{snap['renewable_share']:.1f}%" if snap.get("renewable_share") is not None else "—",
                        delta=delta_text(snap.get("renewable_share"), prev.get("renewable_share")),
                    )

                    # ---------- current 48h view ----------
                    if system_period == "48 tundi":
                        if region == "EE":
                            ee_sys = system_df.copy().sort_values("time_utc") if not system_df.empty else pd.DataFrame()
                            ee_gdf, ee_gst = entsoe_generation_results.get("EE", (pd.DataFrame(), None))
                            ee_ldf, ee_lst = entsoe_load_results.get("EE", (pd.DataFrame(), None))

                            chart = _build_system_history_chart("EE", ee_sys, ee_gdf, ee_ldf)

                            # If the live Elering/ENTSO-E time series are unavailable, use only a
                            # validated persisted official snapshot history.
                            if chart.empty:
                                hist = snapshot_history_df(baltic_system_snapshot, "EE")
                                if not hist.empty:
                                    parts = []
                                    for col, label in [
                                        ("production_mw", "Tootmine"),
                                        ("consumption_mw", "Tarbimine"),
                                        ("renewable_mw", "Taastuvtootmine"),
                                    ]:
                                        if col in hist.columns:
                                            q = hist[["time_utc", "time_local", col]].copy().dropna(subset=[col])
                                            if not q.empty:
                                                q["MW"] = pd.to_numeric(q[col], errors="coerce")
                                                q["series"] = label
                                                parts.append(q[["time_utc", "time_local", "MW", "series"]])
                                    if parts:
                                        chart = pd.concat(parts, ignore_index=True)
                                        st.info("Graafik kasutab viimast edukat ametlikku GitHub snapshot-ajalugu.")

                            if chart.empty:
                                st.warning(
                                    "Eesti graafiku jaoks puudub praegu nii värske Eleringi/ENTSO-E aegrida "
                                    "kui ka ametlik snapshot-ajalugu. KPI-d võivad olla saadaval eraldi viimasest vaatlusest."
                                )
                            else:
                                cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=48)
                                chart = chart[chart["time_utc"] >= cutoff]
                                fig = px.line(
                                    chart,
                                    x="time_local",
                                    y="MW",
                                    color="series",
                                    labels={"time_local": "Aeg", "series": "Näitaja"},
                                    title="Eesti tegelik tootmine, tarbimine ja taastuvtootmine",
                                )
                                st.plotly_chart(fig, use_container_width=True)
                                source_links(("elering_system", "EE production/load primary"), ("entsoe_tp", "renewables and fallback"), ("baltic_snapshot", "fallback only"))
                                _shown_series = sorted(chart["series"].dropna().unique().tolist())
                                st.caption("Graafikul: " + ", ".join(_shown_series))

                            source_badge(
                                "Elering / ENTSO-E 🇪🇪",
                                level="ok" if not chart.empty else "error",
                                detail=snap.get("source", "allikas puudub"),
                            )

                        else:
                            gdf, gst = entsoe_generation_results.get(region, (pd.DataFrame(), None))
                            ldf, lst = entsoe_load_results.get(region, (pd.DataFrame(), None))
                            chart = _build_system_history_chart(region, pd.DataFrame(), gdf, ldf)

                            if chart.empty:
                                hist = snapshot_history_df(baltic_system_snapshot, region)
                                if not hist.empty:
                                    parts = []
                                    for col, label in [
                                        ("production_mw", "Tootmine"),
                                        ("consumption_mw", "Tarbimine"),
                                        ("renewable_mw", "Taastuvtootmine"),
                                    ]:
                                        if col in hist.columns:
                                            q = hist[["time_utc", "time_local", col]].copy().dropna(subset=[col])
                                            if not q.empty:
                                                q["MW"] = pd.to_numeric(q[col], errors="coerce")
                                                q["series"] = label
                                                parts.append(q[["time_utc", "time_local", "MW", "series"]])
                                    if parts:
                                        chart = pd.concat(parts, ignore_index=True)
                                        st.info("Kasutatakse viimast edukat ENTSO-E GitHub snapshot-ajalugu.")

                            if chart.empty:
                                st.warning(f"{name}: tegelik ajalooline aegrida pole hetkel saadaval.")
                            else:
                                cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=48)
                                chart = chart[chart["time_utc"] >= cutoff]
                                fig = px.line(
                                    chart,
                                    x="time_local",
                                    y="MW",
                                    color="series",
                                    labels={"time_local": "Aeg", "series": "Näitaja"},
                                    title=f"{name} tegelik tootmine, tarbimine ja taastuvtootmine",
                                )
                                st.plotly_chart(fig, use_container_width=True)
                                source_links(("entsoe_tp", "A75 generation + A65 load"), ("baltic_snapshot", "fallback only"))

                            source_badge(
                                f"ENTSO-E {flag_label(region)}",
                                level="ok" if not chart.empty else "error",
                                detail=(gst.error if gst is not None and not gst.ok else "A75 generation + A65 load"),
                            )

                    # ---------- user-selected historical view ----------
                    else:
                        load_key = f"system_hist_load_{region}_{system_period}"
                        state_key = f"system_hist_{region}_{system_period}"

                        if st.button(f"Laadi {system_period} — {name}", key=load_key):
                            with st.spinner(f"Laadin {name} süsteemiandmeid: {system_period}..."):
                                token = secret("ENTSOE_API_KEY")

                                if region == "EE":
                                    ee_hist, ee_errors = load_elering_system_history(system_days)
                                    g_hist, l_hist, entsoe_errors = load_entsoe_system_history(token, "EE", system_days)
                                    chart = _build_system_history_chart("EE", ee_hist, g_hist, l_hist)
                                    errors = list(ee_errors) + list(entsoe_errors)
                                    source_text = (
                                        "Elering actual + ENTSO-E A75/A65"
                                        if not ee_hist.empty
                                        else "ENTSO-E A75/A65 (Elering history unavailable)"
                                    )
                                else:
                                    g_hist, l_hist, errors = load_entsoe_system_history(token, region, system_days)
                                    chart = _build_system_history_chart(region, pd.DataFrame(), g_hist, l_hist)
                                    source_text = "ENTSO-E A75/A65"

                                st.session_state[state_key] = {
                                    "chart": chart,
                                    "errors": errors,
                                    "source": source_text,
                                }

                        loaded = st.session_state.get(state_key)
                        if loaded:
                            chart = loaded.get("chart", pd.DataFrame())
                            errors = loaded.get("errors", [])
                            source_text = loaded.get("source", "ametlik allikas")

                            if chart is None or chart.empty:
                                st.warning(
                                    f"{name}: valitud perioodi jaoks ei saadud valideeritud tegelikke andmeid. "
                                    "Puuduvat osa ei täideta."
                                )
                            else:
                                chart_show = _aggregate_system_history(chart, system_period)
                                fig = px.line(
                                    chart_show,
                                    x="time_local",
                                    y="MW",
                                    color="series",
                                    labels={"time_local": "Aeg", "series": "Näitaja"},
                                    title=f"{name} — {system_period}",
                                )
                                st.plotly_chart(fig, use_container_width=True)
                                source_links(("elering_system", "EE when available"), ("entsoe_tp", "EE/LV/LT actual history"))

                                min_t = pd.to_datetime(chart["time_utc"], utc=True, errors="coerce").min()
                                max_t = pd.to_datetime(chart["time_utc"], utc=True, errors="coerce").max()
                                coverage = (
                                    f"{min_t.tz_convert(TALLINN).strftime('%d.%m.%Y %H:%M')} – "
                                    f"{max_t.tz_convert(TALLINN).strftime('%d.%m.%Y %H:%M')}"
                                    if pd.notna(min_t) and pd.notna(max_t)
                                    else "katvus teadmata"
                                )
                                st.caption(f"Allikas: {source_text}. Tegelik andmekatvus: {coverage}.")

                            if errors:
                                with st.expander("Allikapäringu diagnostika"):
                                    for err in errors[:30]:
                                        st.write(f"• {err}")
                        else:
                            st.info(
                                f"Valitud on {system_period}. Ajaloolised andmed laaditakse ainult nupuvajutusel, "
                                "et pikk päring ei aeglustaks BalticPulse'i käivitumist."
                            )

                    # Network context remains current-only and independent from selected history period.
                    if not entsoe_baltic_flows.empty:
                        rel = entsoe_baltic_flows[
                            (entsoe_baltic_flows["from_region"] == region)
                            | (entsoe_baltic_flows["to_region"] == region)
                        ].copy()
                        if not rel.empty:
                            latest_rows = []
                            for (border, direction), gx in rel.groupby(["border", "direction"]):
                                row = gx.sort_values("time_utc").tail(1).iloc[0]
                                latest_rows.append(
                                    {
                                        "Piir": flag_label(border),
                                        "Suund": flag_label(direction),
                                        "Voog MW": row["flow_mw"],
                                        "Vaatlus": row["time_local"],
                                    }
                                )
                            st.markdown("#### Piiriülesed füüsilised vood")
                            st.dataframe(
                                pd.DataFrame(latest_rows),
                                hide_index=True,
                                use_container_width=True,
                                column_config={
                                    "Voog MW": st.column_config.NumberColumn(format="%.0f")
                                },
                            )
                            source_link("entsoe_tp", note="A11 actual physical flow")
                            st.caption(
                                "ENTSO-E A11 actual physical flow. Võrguvood on hetkevaade ega muutu "
                                "ülaltoodud ajaloo perioodivalikuga."
                            )


        elif route == "tootmine":
            st.markdown("### ENTSO-E Transparency Platform — Baltikumi tegelik tootmine ja Eesti piiriülesed füüsilised vood")
            st.caption("Baltikumi tootmisjaotus: A75 / A16 realised; koormus: A65. Eesti füüsilised vood: A11. Need on ENTSO-E Transparency Platformi allikaandmed, mitte dashboardis tuletatud väärtused.")

            gen_tabs = st.tabs(["🇪🇪 Eesti", "🇱🇻 Läti", "🇱🇹 Leedu"])
            for region, panel in zip(BALTICS, gen_tabs):
                with panel:
                    name = {"EE": "Eesti", "LV": "Läti", "LT": "Leedu"}[region]
                    gdf, gst = entsoe_generation_results[region]
                    st.markdown(f"#### {name} tegelik elektritootmine tootmisliigi kaupa")
                    if gdf.empty:
                        st.warning(gst.error or gst.note or f"{name} ENTSO-E tootmisandmed pole saadaval.")
                    else:
                        g = gdf.dropna(subset=["generation_mw"]).copy()
                        fig = px.area(g, x="time_local", y="generation_mw", color="technology",
                                      labels={"time_local": "Aeg", "generation_mw": "MW", "technology": "Tootmisliik"})
                        fig.update_layout(legend_title_text="Tootmisliik")
                        st.plotly_chart(fig, use_container_width=True)
                        source_link("entsoe_tp", note=f"{region} A75 actual generation by type")
                        latest_t = g["time_utc"].max()
                        latest_g = (g[g["time_utc"] == latest_t]
                                    .groupby("technology", as_index=False)["generation_mw"]
                                    .sum().sort_values("generation_mw", ascending=False))
                        st.dataframe(latest_g, hide_index=True, use_container_width=True,
                                     column_config={"generation_mw": st.column_config.NumberColumn("MW", format="%.1f")})
                        st.caption(f"Uusim ENTSO-E tootmisvaatlus: {fmt_age(latest_t)} tagasi.")

        elif route == "vood":
            st.markdown("#### Eesti–Soome ja Eesti–Läti füüsilised vood")
            if entsoe_flows.empty:
                st.warning("ENTSO-E piiriülesed füüsilised vood pole hetkel saadaval.")
            else:
                f = entsoe_flows.copy()
                # Directional series are shown explicitly; signed_mw is only used for Estonia-centric net view.
                f["direction_label"] = f["direction"].map(flag_label)
                f["border_label"] = f["border"].map(flag_label)
                fig = px.line(f, x="time_local", y="flow_mw", color="direction_label", facet_row="border_label",
                              labels={"time_local": "Aeg", "flow_mw": "MW", "direction_label": "Suund", "border_label": "Piir"})
                st.plotly_chart(fig, use_container_width=True)
                source_link("entsoe_tp", note="A11 directional physical flows")
                net = f.groupby(["time_utc", "time_local", "border"], as_index=False)["signed_mw"].sum()
                net["border_label"] = net["border"].map(flag_label)
                fig2 = px.line(net, x="time_local", y="signed_mw", color="border_label",
                               labels={"time_local": "Aeg", "signed_mw": "Eesti netoeksport (+) / netoimport (−), MW", "border_label": "Piir"})
                fig2.add_hline(y=0, line_dash="dash")
                st.plotly_chart(fig2, use_container_width=True)
                source_link("entsoe_tp", note="A11 flows aggregated to Estonia net view")
                st.caption("Netovoo märk on defineeritud Eesti vaates: + = eksport Eestist, − = import Eestisse. Alusread jäävad eraldi suunaga nähtavaks.")

        elif route == "brent":
            st.markdown("### 🛢️ Toorained ja CO₂")
            st.markdown("#### Muud fundamentaalhinnad")
            l, r = st.columns(2)

            with l:
                st.metric("🌍 Brent spot (EIA viimane päevahind)", f"{brent_latest:.1f} $/bbl" if brent_latest is not None else "—")
                st.caption(f"Viimane vaatlus: {pd.Timestamp(_brent_obs).strftime('%d.%m.%Y') if pd.notna(_brent_obs) else 'puudub'}. "
                           + ("Vanem avaldatud hind — ära käsitle seda tänase hinnana." if brent_latest is not None and not _brent_recent else ""))
                if brent_latest is not None and not brent_df.empty:
                    fig = px.line(
                        brent_df.tail(180), x="date", y="price_usd_bbl",
                        labels={"date":"Kuupäev","price_usd_bbl":"$/bbl"},
                        title="Europe Brent Spot Price FOB — EIA",
                    )
                    st.plotly_chart(fig, use_container_width=True)
                    source_link("eia_brent")
                else:
                    st.warning(brent_status.error or "EIA Brent spot-hinna andmed puuduvad. ICE futuur on allpool eraldi.")

                st.markdown("#### 🛢️ ICE Brent futuurid")
                _bkey = _future_key_rows(futures_snapshot, "brent")
                _bcurve = _future_curve_rows(futures_snapshot, "brent")
                _render_futures_market_state(_futures_market_state("brent", futures_snapshot))
                _bmeta = futures_snapshot.get("brent", {}) if futures_snapshot else {}
                if _bkey.empty:
                    _b_updated, _b_errors = _futures_diag(futures_snapshot, "brent")
                    st.warning(
                        f"Brent futuuride viimast hinnaseeriat pole saadaval. Snapshot: {_b_updated}. "
                        "Allikas: ICE Futures Europe delayed market data."
                    )
                    if _b_errors:
                        with st.expander("Brent futuuride diagnostika", expanded=True):
                            for err in _b_errors:
                                st.write(f"• {err}")
                else:
                    st.dataframe(
                        _bkey, hide_index=True, use_container_width=True,
                        column_config={
                            "last": st.column_config.NumberColumn("Viimane $/bbl", format="%.2f"),
                            "volume": st.column_config.NumberColumn("Volume", format="%.0f"),
                        },
                    )
                    source_links(("ice_brent", "delayed futures data"), ("futures_snapshot", "GitHub Actions snapshot"))
                    if not _bcurve.empty:
                        _bc = _bcurve.copy()
                        _bc["delivery_start"] = pd.to_datetime(_bc["delivery_start"], errors="coerce")
                        _bc = _bc.dropna(subset=["delivery_start", "last"]).sort_values("delivery_start")
                        if not _bc.empty:
                            _figb = px.line(
                                _bc, x="delivery_start", y="last", markers=True,
                                hover_data=[c for c in ["contract", "volume", "time"] if c in _bc.columns],
                                labels={"delivery_start":"Tarnekuu", "last":"$/bbl"},
                                title="ICE Brent Crude Futures forward curve",
                            )
                            st.plotly_chart(_figb, use_container_width=True)
                            source_links(("ice_brent", "forward curve"), ("futures_snapshot", "GitHub Actions snapshot"))
                    st.caption("Allikas: ICE Futures Europe Brent Crude Futures; turuandmed on viitega.")

            with r:
                st.metric("EUA oksjon", f"{eua_latest:.2f} €/tCO₂" if eua_latest is not None else "—")
                if not eua_df.empty:
                    fig = px.line(
                        eua_df, x="date", y="price_eur_tco2", markers=True,
                        labels={"date":"Oksjonipäev","price_eur_tco2":"€/tCO₂"},
                        title="EUA primaaroksjoni clearing price — EEX",
                    )
                    st.plotly_chart(fig, use_container_width=True)
                    source_link("eex_eua", note="primary auction clearing price")
                else:
                    st.warning(eua_status.error or "EEX EUA oksjoniandmed pole saadaval.")

        elif route == "umm":
            render_policy(entsoe_key, today)
        elif route == "kvaliteet":
            st.markdown("### Andmekvaliteedi ja ulatuse reeglid")
            st.markdown(
                """
        - **Ei kasutata sünteetilisi varuväärtusi.** API tõrke korral näidatakse puuduvat väärtust või veateadet.
        - **Päev-ette hind ≠ lõpptarbija hind.** Maksud, võrgutasud ja müüja marginaal ei kuulu börsihinna sisse.
        - **Värskus on osa andmekvaliteedist.** Spot-hind seotakse täpselt käimasoleva MTU-ga; Eleringi tootmise ja tarbimise põhiväärtust lubatakse kuni 15 min vanusena; vanem väärtus ei ole “praegu” ja seda ei asendata ENTSO-E-ga. ENTSO-E tootmisliikide ning piiriüleste voogude väärtused on eraldi allikad ja nende värskus kuvatakse eraldi.
        - **ENTSO-E ristkontroll:** Balti tootmisjaotus (A75) ja EE–FI/EE–LV füüsilised vood (A11) pärinevad Transparency Platformist. Eleringi kogutootmist ja ENTSO-E tootmisliike ei sunnita kunstlikult võrdseks, sest avaldamisajad ja metoodika võivad erineda.
        - **Gaasihoidlad on päevased.** AGSI+ viimane kirje kajastab gaasipäeva, mitte hetke intraday taset.
        - **Fundamentaalid:** TTF/LVA-EST/FIN/LTU NGP = EEX current files (15-min refresh); TTF 60 päeva final history on eraldi ajaloo jaoks. Brent = U.S. EIA päevane Europe Brent Spot Price FOB; EUA = EEX primaaroksjoni clearing price. Päevaseid/event-põhiseid instrumente ei nimetata intraday reaalajaks.
        - **Fallback:** kui Eleringi tootmine/tarbimine puudub, kasutatakse ainult ENTSO-E A75/A65 tegelikke vaatlusi; sünteetilist varuväärtust ei looda.
                """
            )

    st.divider()
    st.caption("BalticPulse · Allikad: Elering, ENTSO-E Transparency Platform, GIE AGSI+, EEX, U.S. EIA. Põhimõte: parem puuduv number kui kontrollimata number.")


dashboard_navigation()
