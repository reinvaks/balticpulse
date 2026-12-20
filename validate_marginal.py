"""Rolling out-of-sample diagnostic of the deployed BalticHub pilot.

Runs only against public market data through the repository's existing ENTSOE key.
No raw prices or credentials are persisted. Actual generation corroborates
physical operation, not the identity of the auction's marginal bid.
"""
from __future__ import annotations
import ast
import json
import os
from pathlib import Path
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
from energy_sources import fetch_elering_prices, fetch_eex_eua_auction

ROOT=Path(__file__).resolve().parent
REPORT=ROOT/"data/marginal_validation.json"
DAYS=28
VERSION="ZEW-pilot-v2"
# Execute only the pure helpers of the ACTUAL deployed app, not its Streamlit UI.
# Explicit allowlist makes missing/renamed helpers a hard failure, not a silent
# validation of a different reimplementation.
NAMES={
    "_np_expected_intervals","_gas_cost_range","_marginal_xml_series",
    "_marginal_entsoe_request","_marginal_build_capacity_profiles",
    "_marginal_eua_value","_marginal_cost_bands","_marginal_physical_frame",
    "_marginal_dual_zone",
}
CONSTANTS={"MARGINAL_PILOT_ZONES","MARGINAL_TARGETS","MARGINAL_RES","MARGINAL_NEIGHBOURS"}
def load_model():
    tree=ast.parse((ROOT/"energy.app.py").read_text(encoding="utf-8"))
    nodes=[n for n in tree.body if
           (isinstance(n,ast.FunctionDef) and n.name in NAMES) or
           (isinstance(n,ast.Assign) and any(isinstance(i,ast.Name) and i.id in CONSTANTS for i in n.targets))]
    env={"pd":pd}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"energy.app.py (model helpers)","exec"),env)
    if not NAMES.union(CONSTANTS).issubset(env):
        raise RuntimeError("Deployed model helpers missing")
    return env
M=load_model()
ZONES=M["MARGINAL_PILOT_ZONES"]
DOMAINS={**ZONES,"PL":"10YPL-AREA-----S","SE1":"10Y1001A1001A44P",
         "SE3":"10Y1001A1001A46L","SE4":"10Y1001A1001A47J","NO4":"10YNO-4--------9"}
grid_for=M["_np_expected_intervals"]
request=M["_marginal_entsoe_request"]
target_names=M["MARGINAL_TARGETS"]

def bounds(day):
    grid=grid_for(day)
    return grid[0],grid[-1]+pd.Timedelta(minutes=15)

def fetch_range(token,params,start,end):
    """Chunk large requests; preserve gaps and reject conflicts."""
    parts={}
    t=start
    while t<end:
        e=min(t+pd.Timedelta(days=7),end)
        grid=pd.date_range(t,e,freq="15min",inclusive="left")
        for key,s in request(token,params,t,e,grid).items():
            parts.setdefault(key,[]).append(s)
        t=e
    return {k:pd.concat(v).sort_index() for k,v in parts.items()}

def main():
    token=os.environ.get("ENTSOE_API_KEY")
    today=pd.Timestamp.now(tz="Europe/Stockholm").normalize()
    # Allow two days for measured generation revisions; use complete CET days.
    last=(today-pd.DateOffset(days=2)).date()
    dates=pd.date_range(pd.Timestamp(last)-pd.Timedelta(days=DAYS-1),pd.Timestamp(last),freq="D")
    first=dates[0].date()
    start,_=bounds(str(first)); _,end=bounds(str(last))
    hist_start=start-pd.Timedelta(days=15)
    ys=pd.Timestamp(year=first.year,month=1,day=1,tz="Europe/Stockholm").tz_convert("UTC")
    ye=(ys.tz_convert("Europe/Stockholm")+pd.DateOffset(years=1)).tz_convert("UTC")
    if first.year!=last.year:
        # Keep capacity data tied to same calendar year; don't silently use
        # next year's installed power for prior-year periods.
        dates=dates[dates.year==last.year]
        first=dates[0].date(); start,_=bounds(str(first)); hist_start=start-pd.Timedelta(days=15)
        ys=pd.Timestamp(year=last.year,month=1,day=1,tz="Europe/Stockholm").tz_convert("UTC")
        ye=(ys.tz_convert("Europe/Stockholm")+pd.DateOffset(years=1)).tz_convert("UTC")
    base={"schema_version":1,"model":VERSION,"generated_at":datetime.now(timezone.utc).isoformat(),
          "from":str(first),"to":str(last),"days_requested":len(dates),
          "fuel_policy":"EEX final NGP D-2, EUA latest auction <= D-2; retrospective proxy, not contemporaneous gas bids",
          "validation_scope":"Independent price publication check and actual-generation corroboration, NOT true marginal auction labels. Archived forecasts may have been revised.",
          "regions":[],"inputs":{}}
    if not token:
        base["status"]="missing_entsoe_key"
        return base
    jobs={}
    for z,domain in DOMAINS.items():
        jobs[(z,"price")] = ({"documentType":"A44","in_Domain":domain,"out_Domain":domain,
                              "contract_MarketAgreement.type":"A01"},start,end)
        if z not in ZONES: continue
        jobs[(z,"load")]=({"documentType":"A65","processType":"A01","outBiddingZone_Domain":domain},start,end)
        jobs[(z,"generation")]=({"documentType":"A71","processType":"A01","in_Domain":domain},start,end)
        jobs[(z,"renewables")]=({"documentType":"A69","processType":"A01","in_Domain":domain},start,end)
        jobs[(z,"position")]=({"documentType":"A25","businessType":"B09","Contract_MarketAgreement.Type":"A01",
                               "in_Domain":domain,"out_Domain":domain},start,end)
        jobs[(z,"actual")]=({"documentType":"A75","processType":"A16","in_Domain":domain},hist_start,end)
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures={k:pool.submit(fetch_range,token,*v) for k,v in jobs.items()}
        cap_futures={z:pool.submit(request,token,{"documentType":"A68","processType":"A33",
                          "in_Domain":domain},ys,ye) for z,domain in ZONES.items()}
        raw={k:f.result() for k,f in futures.items()}
        caps_raw={z:f.result() for z,f in cap_futures.items()}
    for z in ZONES:
        base["inputs"][z]={k:int(sum(s.notna().sum() for s in raw.get((z,k),{}).values()))
                           for k in ("price","load","generation","renewables","position","actual")}
        base["inputs"][z]["capacity_types"]=len(caps_raw[z])
    # Elering NPS is the direct national Nord Pool republication. Compare
    # ENTSO-E A44 for the same delivery periods before tagging candidates.
    try:
        chunks=[]; t=start
        while t<end:
            e=min(t+pd.Timedelta(days=7),end)
            df,st=fetch_elering_prices(t.to_pydatetime(),e.to_pydatetime())
            if st.ok and not df.empty: chunks.append(df)
            t=e
        el=pd.concat(chunks,ignore_index=True) if chunks else pd.DataFrame()
    except Exception: el=pd.DataFrame()
    base["inputs"]["elering_rows"]=len(el)
    try:
        eua,st=fetch_eex_eua_auction()
        if not st.ok: eua=pd.DataFrame()
    except Exception: eua=pd.DataFrame()
    try:
        gas_archive=pd.read_csv(ROOT/"data/ngp_daily.csv")
        gas_archive["date"]=pd.to_datetime(gas_archive["date"],errors="coerce").dt.date
    except Exception:
        gas_archive=pd.DataFrame(columns=["date","area","price_eur_mwh"])
    base["inputs"]["gas_archive_rows"]=len(gas_archive)
    base["inputs"]["eua_rows"]=len(eua)
    for z in ZONES:
        count={"zone":z,"periods":0,"price_checked":0,"forecast_valid":0,"local":0,
               "profile_periods":0,"fuel_periods":0,"targets":{}}
        zactual=raw.get((z,"actual"),{})
        if not el.empty:
            local_price=el.loc[el["region"].eq(z)].drop_duplicates("time_utc").set_index("time_utc")["price"]
        else: local_price=pd.Series(dtype=float)
        for day in dates:
            d=str(day.date()); grid=grid_for(d); n=len(grid)
            count["periods"]+=n
            start_day=grid[0]
            prev_end=start_day-pd.Timedelta(days=1)
            prev_grid=pd.date_range(prev_end-pd.Timedelta(days=14),prev_end,freq="15min",inclusive="left")
            hist={k:v.reindex(prev_grid) for k,v in zactual.items()}
            caps,profiles=M["_marginal_build_capacity_profiles"](caps_raw[z],hist,prev_grid)
            if profiles: count["profile_periods"]+=n
            # Explicit past-only price inputs: D-2 archive values, no forward
            # filling across missing gas days; timestamp relabelled for same-model
            # cost calculation, because it serves as a historical price proxy.
            gas_day=(day-pd.Timedelta(days=2)).date()
            gas={}
            for area in ("LVA-EST","FIN","LTU","TTF"):
                g=gas_archive.loc[(gas_archive["area"]==area)&(gas_archive["date"]==gas_day)]
                if not g.empty:
                    gas[area]=g.assign(delivery_date=day.date())[["delivery_date","price_eur_mwh"]]
            ec=eua.loc[pd.to_datetime(eua["date"],errors="coerce").dt.date<=gas_day] if not eua.empty else eua
            if M["_marginal_cost_bands"](z,d,gas,ec): count["fuel_periods"]+=n
            da={k:{p:s.reindex(grid) for p,s in raw.get((z,k),{}).items()}
                for k in ("load","generation","renewables","position")}
            all_price={other:rs["total"].reindex(grid) for other in DOMAINS
                       if "total" in (rs:=raw.get((other,"price"),{}))}
            prices=local_price.reindex(grid)
            ref=all_price.get(z,pd.Series(index=grid,dtype=float))
            same=prices.notna()&ref.notna()&(prices-ref).abs().le(.10)
            count["price_checked"]+=int(same.sum())
            frame=M["_marginal_physical_frame"](da,caps,grid)
            count["forecast_valid"]+=int(frame.get("valid",pd.Series(False,index=grid)).sum())
            # Strict complete day price cross-check matches app daily guard.
            if not same.all(): continue
            diag={}
            M["_marginal_dual_zone"](z,d,prices,da,caps,profiles,gas,ec,all_price,diagnostics=diag)
            count["local"]+=int(diag.get("local",pd.Series(False,index=grid)).sum())
            for p,detail in diag.get("targets",{}).items():
                stats=count["targets"].setdefault(p,{"technology":target_names[p],"quantity":0,"cost":0,
                  "dual":0,"actual_available":0,"actual_operating":0,"actual_within_quantity_band":0,
                  "hard":0})
                q=detail["quantity"]; match=detail["matched"]
                stats["quantity"]+=int(q.sum()); stats["cost"]+=int(detail["cost"].sum())
                stats["dual"]+=int(match.sum()); stats["hard"]+=int(detail["hard"].sum())
                actual=zactual.get(p,pd.Series(dtype=float)).reindex(grid)
                observed=match&actual.notna()
                stats["actual_available"]+=int(observed.sum())
                stats["actual_operating"]+=int((observed&actual.gt(5)).sum())
                stats["actual_within_quantity_band"]+=int((observed&actual.ge(detail["min_mw"]-25)&
                                                          actual.le(detail["max_mw"]+25)).sum())
        base["regions"].append(count)
    expected=sum(r["periods"] for r in base["regions"])
    valid=sum(r["forecast_valid"] for r in base["regions"])
    dual=sum(t["dual"] for r in base["regions"] for t in r["targets"].values())
    base["status"]="diagnostic_completed" if valid and dual else "insufficient_inputs_or_no_dual_matches"
    base["total_periods"]=expected; base["forecast_valid_periods"]=valid; base["dual_matches"]=dual
    return base

if __name__=="__main__":
    report=main()
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False)+"\n",encoding="utf-8")
    print(json.dumps(report,ensure_ascii=False,indent=2))
