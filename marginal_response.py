"""Price-response screen, not recovery of anonymous marginal bids.

Historical hourly changes in dispatchable production and DA price are matched
to the delivery interval's price and hour. IEA marginal-mix delta method is
inspiration, but this price-conditioned association is NOT IEA's emissions
method or a causal estimate. Public A44 is the coupled auction clearing price;
Elering/Nord Pool cross-check for EE/LV/LT/FI.
"""
from __future__ import annotations
import json, os
from pathlib import Path
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import pandas as pd
import numpy as np
import requests
from validate_marginal import M, fetch_range, grid_for
from fetch_entsoe_day_ahead_map import COUNTRIES
from energy_sources import fetch_elering_prices, fetch_eex_eua_auction
from umm_availability import prepare as prepare_umm, interval_units, constrain

ROOT=Path(__file__).resolve().parent
OUT=ROOT/"data/marginal_response.json"
ZONES={z:eic for v in COUNTRIES.values() for z,eic in v["zones"].items()}
ZONES["NO4"]="10YNO-4--------9"
# ENTSO-E generation types. Do not treat wind, solar or run-of-river
# as dispatchable; their bids can nevertheless be marginal.
GROUPS={"Gaas":["B04"],"Põlevkivi":["B07"],"Kivisüsi":["B05"],
        "Pruunsüsi":["B02"],"Hüdro (reguleeritav)":["B12","B27"],
        "Pumphüdro":["B10","B32"],"Biomass":["B01"],"Tuumaenergia":["B14"],
        "Nafta":["B06"],"Muud juhitavad":["B03","B08","B09","B17"],
        "Salvestus":["B25"]}
# Direct neighbours only; price equality is evidence of possible coupling,
# NOT a demonstration of price origin (especially with flow-based coupling).
EDGES=[("EE","FI"),("EE","LV"),("LV","LT"),("LT","PL"),("LT","SE4"),
       ("FI","SE1"),("FI","SE3"),("FI","NO4"),("SE1","SE2"),("SE1","NO4"),
       ("SE2","SE3"),("SE3","SE4"),("SE3","DK1"),("SE4","DK2"),
       ("SE4","DE-LU"),("SE4","PL"),("DK1","DK2"),("DK1","DE-LU"),
       ("DK1","NL"),("DK2","DE-LU"),("DE-LU","NL"),("DE-LU","BE"),
       ("DE-LU","FR"),("DE-LU","AT"),("DE-LU","CZ"),("DE-LU","PL"),
       ("BE","NL"),("BE","FR"),("FR","ES"),("ES","PT"),("AT","CZ"),
       ("AT","HU"),("AT","SI"),("CZ","PL"),("CZ","SK"),("SK","PL"),
       ("SK","HU"),("HU","RO"),("HU","HR"),("HU","SI"),("SI","HR"),
       ("HR","HU"),("RO","BG"),("BG","GR")]
def aggregate_hour(s):
    # No interpolation over missing observations. ENTSO-E hourly values
    # were expanded to quarters by the XML parser.
    return s.resample("1h").mean().where(s.resample("1h").count()==4)
def events(price,raw,residual=None):
    p=aggregate_hour(price)
    g={}
    for name,codes in GROUPS.items():
        ss=[aggregate_hour(raw[k].reindex(price.index)) for k in codes if k in raw]
        if ss: g[name]=pd.concat(ss,axis=1).sum(axis=1,min_count=len(ss))
    if not g:return pd.DataFrame(),{}
    gen=pd.DataFrame(g)
    # A technology with rarely reported data is not assumed to be zero.
    gen=gen.loc[:,gen.notna().mean()>=.50]
    if gen.empty:return pd.DataFrame(),{}
    dp=p.diff(); dg=gen.diff()
    both=dg.notna().mean(axis=1).ge(.75)&p.notna()&p.shift(1).notna()
    signed=dg.mul(np.sign(dp),axis=0)
    # Same direction as rising/falling price; total dispatchable generation
    # must also move in that direction. This is observational association.
    valid=both&dp.abs().ge(8)&signed.sum(axis=1).gt(5)
    positive=signed.clip(lower=0)
    shares=positive.div(positive.sum(axis=1).replace(0,np.nan),axis=0)
    result=shares.loc[valid].copy()
    # Price at high-price endpoint; match with comparable historical hours.
    result["price"]=pd.concat([p,p.shift(1)],axis=1).max(axis=1).loc[valid]
    # Associate event with the higher-price endpoint, not the later clock hour.
    high_time=pd.Series(p.index,index=p.index).where(dp.ge(0),pd.Series(p.index-pd.Timedelta(hours=1),index=p.index))
    result["hour"]=high_time.loc[valid].dt.tz_convert("Europe/Stockholm").dt.hour
    if residual is not None:
        rr=aggregate_hour(residual.reindex(price.index))
        result["residual"]=rr.where(dp.ge(0),rr.shift(1)).loc[valid]
    result["date"]=result.index.tz_convert("Europe/Stockholm").date
    # Need demonstrated production, but not a nameplate-capacity estimate.
    output={k:float(v.quantile(.95)) for k,v in gen.items() if v.notna().any()}
    return result,output
def estimate(ev,price,hour,residual=None):
    if ev.empty or pd.isna(price):return {},0,""
    distance=(ev["hour"]-hour).abs().map(lambda x:min(x,24-x))
    # Prefer same hour band, broaden only with explicitly weaker evidence.
    for level,tol,hrs in (("prognoos",max(20,abs(price)*.20),3),
                           ("sobiv",max(20,abs(price)*.20),3),
                           ("lai",max(45,abs(price)*.40),6)):
        near=ev.loc[ev["price"].sub(price).abs().le(tol)&distance.le(hrs)]
        if level=="prognoos":
            if residual is None or pd.isna(residual) or "residual" not in near:continue
            near=near.loc[near["residual"].sub(residual).abs().le(max(75,abs(residual)*.15))]
        if len(near)<8 or near["date"].nunique()<3:continue
        # Equal weight per historical day, so many changes on one day cannot dominate.
        scores=near.drop(columns=["price","hour","residual"],errors="ignore").groupby("date").mean()
        score=scores.mean().dropna().sort_values(ascending=False)
        score=score[score.ge(.20)&score.ge(score.iloc[0]*.65)] if len(score) else score
        if not score.empty:return {str(k):round(float(v),3) for k,v in score.items()},len(near),level
    return {},0,""
def cost_bands(zone,day,gas,eua):
    b=M["_marginal_cost_bands"](zone,day,gas,eua)
    return {{"B04":"Gaas","B07":"Põlevkivi"}[k]:v for k,v in b.items()}
def classify(ev, output, price, hour, bands, residual=None):
    if pd.isna(price):return ("andmelünk",[],0)
    if price<=0:return ("mittepositiivne hind",[],0)
    scores,n,level=estimate(ev,price,hour,residual)
    # Fuel-cost consistency strengthens evidence but cannot prove causality.
    if scores:
        corroborated=[k for k in scores if k in bands and bands[k][0]<=price<=bands[k][1]]
        if len(corroborated)==1 and len(scores)==1 and level in ("sobiv","prognoos"):
            return ("kulu + prognoos + reaktsioon" if level=="prognoos" else "kulu + reaktsioon",corroborated,n)
        return ("prognoos + reaktsioon" if level=="prognoos" else "tootmisreaktsioon" if level=="sobiv" else "lai võrdlus",list(scores),n)
    compatible=[k for k,(lo,hi) in bands.items() if output.get(k,0)>5 and lo<=price<=hi]
    if compatible:return ("ainult kuluvaste",compatible,0)
    return ("tõendeid vähe",[],0)
def get_inputs(token,start,end,hist_end):
    jobs={}
    for z,eic in ZONES.items():
        jobs[z,"price"]=(dict(documentType="A44",in_Domain=eic,out_Domain=eic),start,end)
        jobs[z,"actual"]=(dict(documentType="A75",processType="A16",in_Domain=eic),start,hist_end)
        jobs[z,"load"]=(dict(documentType="A65",processType="A01",outBiddingZone_Domain=eic),start,end)
        jobs[z,"res"]=(dict(documentType="A69",processType="A01",in_Domain=eic),start,end)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures={k:pool.submit(fetch_range,token,*v) for k,v in jobs.items()}
        return {k:f.result() for k,f in futures.items()}
# Fraunhofer Energy-Charts reports country data; never allocate a national
# aggregate to Swedish/Danish/Norwegian bidding zones or Germany-Luxembourg.
EC_COUNTRY={z:z.lower() for z in ZONES if len(z)==2}
EC_NAMES={"biomass":"B01","fossil brown coal/lignite":"B02","fossil lignite":"B02",
          "fossil coal-derived gas":"B03","fossil gas":"B04","natural gas":"B04",
          "fossil hard coal":"B05","hard coal":"B05","fossil oil":"B06",
          "fossil oil shale":"B07","fossil peat":"B08","geothermal":"B09",
          "hydro pumped storage":"B10","hydro water reservoir":"B12",
          "hydro reservoir":"B12","nuclear":"B14","waste":"B17","battery storage":"B25",
          "lignite":"B02","pumped storage":"B10","gas":"B04"}
def energy_charts(z,start,end,grid):
    if z not in EC_COUNTRY:return {}
    try:
        r=requests.get("https://api.energy-charts.info/v2/public_power",
                       params={"country":EC_COUNTRY[z],"start":start.isoformat(),"end":end.isoformat()},timeout=(5,25))
        r.raise_for_status(); p=r.json()
        step=p.get("interval_minutes")
        if p.get("country")!=EC_COUNTRY[z] or step not in (15,30,60):return {}
        if "cc by" not in str(p.get("license","")).lower():return {}
        ids={}
        for d in p.get("series",[]):
            name=str(d.get("name","")).strip().lower()
            code=EC_NAMES.get(name)
            if code and d.get("unit",p.get("unit"))=="MW":
                if code in ids.values():continue
                ids[d["id"]]=code
        data={c:{} for c in ids.values()}
        for row in p.get("data",[]):
            t=pd.to_datetime(row.get("timestamp"),utc=True,errors="coerce")
            if pd.isna(t):continue
            for key,code in ids.items():
                v=pd.to_numeric(row.get("values",{}).get(key),errors="coerce")
                if pd.isna(v) or v<0:continue
                for off in range(0,step,15):
                    at=t+pd.Timedelta(minutes=off)
                    if at in grid:
                        prev=data[code].get(at,v)
                        data[code][at]=v if prev==v else np.nan
        return {code:pd.Series(d,dtype=float).reindex(grid) for code,d in data.items() if d}
    except Exception:return {}
def residual_forecast(raw,z,grid):
    load=raw.get((z,"load"),{}).get("total",pd.Series(dtype=float)).reindex(grid)
    forecasts=raw.get((z,"res"),{})
    keys=[k for k in ("B16","B18","B19") if k in forecasts]
    if not keys:return pd.Series(index=grid,dtype=float)
    # Same reported forecast types in history and delivery period. If any
    # reported series is missing in an interval, the residual is unknown.
    res=pd.concat([forecasts[k].reindex(grid) for k in keys],axis=1).sum(axis=1,min_count=len(keys))
    return (load-res).where(load.gt(0)&res.ge(0))
def fuel_inputs(day):
    try:
        g=pd.read_csv(ROOT/"data/ngp_daily.csv")
        g["date"]=pd.to_datetime(g["date"],errors="coerce").dt.date
    except Exception:g=pd.DataFrame(columns=["date","area","price_eur_mwh"])
    cutoff=(pd.Timestamp(day)-pd.Timedelta(days=2)).date()
    # Most recent archive day <= D-2, no more than 3 days older.
    lower=(pd.Timestamp(cutoff)-pd.Timedelta(days=3)).date()
    result={}
    for area in ("LVA-EST","FIN","LTU","TTF"):
        rows=g.loc[g["area"].eq(area)&g["date"].between(lower,cutoff)].sort_values("date")
        if not rows.empty:result[area]=rows.tail(1).assign(delivery_date=pd.Timestamp(day).date())
    try:
        e,st=fetch_eex_eua_auction()
        e=e.loc[pd.to_datetime(e["date"],errors="coerce").dt.date<=cutoff] if st.ok and not e.empty else pd.DataFrame()
    except Exception:e=pd.DataFrame()
    return result,e
def summarize(labels):
    counts=Counter(); kinds=Counter(); alternatives=Counter(); coupled=0
    for kind,tech,n,link in labels:
        kinds[kind]+=1
        if len(tech)==1:counts[tech[0]]+=1
        elif tech:
            alternatives[" / ".join(sorted(tech))]+=1
        if link:coupled+=1
    return {"periods":len(labels),"candidates":dict(counts.most_common()),
            "alternatives":dict(alternatives.most_common()),"evidence":dict(kinds),
            "candidate_periods":sum(counts.values())+sum(alternatives.values()),
            "coupled_periods":coupled}
def main():
    token=os.environ.get("ENTSOE_API_KEY","")
    if not token:raise SystemExit("ENTSOE_API_KEY missing")
    today=pd.Timestamp.now(tz="Europe/Stockholm").normalize()
    days=[str(today.date()),str((today+pd.DateOffset(days=1)).date())]
    start=today.tz_convert("UTC")-pd.Timedelta(days=23)
    hist_end=today.tz_convert("UTC")-pd.Timedelta(days=2)
    end=grid_for(days[-1])[-1]+pd.Timedelta(minutes=15)
    train_grid=pd.date_range(start,hist_end,freq="15min",inclusive="left")
    raw=get_inputs(token,start,end,hist_end)
    price={z:raw.get((z,"price"),{}).get("total",pd.Series(dtype=float)) for z in ZONES}
    # Reconstitute historical Baltic prices from Elering's Nord Pool
    # republication when A44 has gaps, while rejecting observed conflicts.
    t=start
    while t<hist_end:
        stop=min(t+pd.Timedelta(days=7),hist_end)
        try:
            el,st=fetch_elering_prices(t.to_pydatetime(),stop.to_pydatetime())
            if st.ok and not el.empty:
                grid=pd.date_range(t,stop,freq="15min",inclusive="left")
                for z in ("EE","LV","LT","FI"):
                    v=el.loc[el["region"].eq(z)].drop_duplicates("time_utc").set_index("time_utc")["price"].reindex(grid)
                    p=price[z].reindex(grid)
                    checked=v.combine_first(p).mask(v.notna()&p.notna()&v.sub(p).abs().gt(.10))
                    price[z]=pd.concat([price[z].loc[~price[z].index.isin(grid)],checked]).sort_index()
        except Exception:pass
        t=stop
    all_grid=pd.date_range(start,end,freq="15min",inclusive="left")
    residual={z:residual_forecast(raw,z,all_grid) for z in ZONES}
    source={z:"ENTSO-E A75" for z in ZONES}
    # Fallback to an entire alternate source only if it yields a usable profile;
    # avoid mixing field definitions or silently substituting missing values.
    profiles={z:events(price[z].reindex(train_grid),raw.get((z,"actual"),{}),residual[z]) for z in ZONES}
    missing=[z for z in EC_COUNTRY if len(profiles[z][0])<30]
    with ThreadPoolExecutor(max_workers=4) as pool:
        ff={z:pool.submit(energy_charts,z,start,hist_end,train_grid) for z in missing}
        for z,f in ff.items():
            alternate=f.result()
            candidate=events(price[z].reindex(train_grid),alternate,residual[z])
            if len(candidate[0])>len(profiles[z][0]) and len(candidate[0])>=30:
                profiles[z]=candidate;raw[z,"actual"]=alternate;source[z]="Fraunhofer Energy-Charts (country)"
    # Nord Pool directly when available; the other SDAC zones use ENTSO-E
    # published clearing prices. Do not equate missing NP with price mismatch.
    portal={"AT":"AT","BE":"BE","BG":"BG","DE-LU":"GER","DK1":"DK1","DK2":"DK2",
            "EE":"EE","FI":"FI","FR":"FR","LV":"LV","LT":"LT","NL":"NL","PL":"PL",
            "RO":"TEL","SI":"ELES","SE1":"SE1","SE2":"SE2","SE3":"SE3","SE4":"SE4","NO4":"NO4"}
    for day in days:
        grid=grid_for(day)
        for group_start in range(0,len(portal),6):
            group=list(portal)[group_start:group_start+6]
            try:
                resp=requests.get("https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices",
                                  params={"date":day,"market":"DayAhead","currency":"EUR",
                                          "deliveryArea":",".join(portal[z] for z in group)},timeout=(4,12))
                resp.raise_for_status()
                payload=resp.json()
                if str(payload.get("currency","")).upper()!="EUR":continue
                for z in group:
                    rows={}
                    for item in payload.get("multiAreaEntries",[]):
                        t=pd.to_datetime(item.get("deliveryStart"),utc=True,errors="coerce")
                        e=pd.to_datetime(item.get("deliveryEnd"),utc=True,errors="coerce")
                        p=pd.to_numeric((item.get("entryPerArea") or {}).get(portal[z]),errors="coerce")
                        if pd.notna(t) and t in grid and e-t==pd.Timedelta(minutes=15) and pd.notna(p):
                            rows[t]=p if t not in rows or rows[t]==p else np.nan
                    n=pd.Series(rows,dtype=float).reindex(grid)
                    old=price[z].reindex(grid)
                    checked=n.combine_first(old).mask(n.notna()&old.notna()&n.sub(old).abs().gt(.10))
                    price[z]=pd.concat([price[z].loc[~price[z].index.isin(grid)],checked]).sort_index()
            except Exception:continue
    # Independent North Pool republication for four zones. Use Elering if
    # A44 missing; hold conflicting observed intervals out.
    for day in days:
        grid=grid_for(day)
        try:
            el,st=fetch_elering_prices(grid[0].to_pydatetime(),(grid[-1]+pd.Timedelta(minutes=15)).to_pydatetime())
            if st.ok and not el.empty:
                for z in ("EE","LV","LT","FI"):
                    v=el.loc[el["region"].eq(z)].drop_duplicates("time_utc").set_index("time_utc")["price"].reindex(grid)
                    p=price[z].reindex(grid)
                    checked=v.combine_first(p).mask(v.notna()&p.notna()&v.sub(p).abs().gt(.10))
                    price[z]=pd.concat([price[z].loc[~price[z].index.isin(grid)],checked]).sort_index()
        except Exception:pass
    report={"model":"response-v5","generated_at":datetime.now(timezone.utc).isoformat(),
            "history_from":str(start.date()),"history_to":str((hist_end-pd.Timedelta(minutes=15)).date()),
            "days":{},"validation":{}}
    # Past-only holdout: train on first 14 days, test final seven. Compare
    # candidate operation only (not the same as true marginal-bid accuracy).
    split=hist_end-pd.Timedelta(days=7)
    for z in ("EE","LV","LT","FI"):
        g=train_grid[train_grid<split]; ev,out=events(price[z].reindex(g),raw.get((z,"actual"),{}),residual[z])
        actual=raw.get((z,"actual"),{})
        tests=price[z].reindex(train_grid[train_grid>=split]).dropna()
        matched=known=operating=0
        base_matched=base_known=base_operating=conditioned=cond_known=cond_operating=0
        for t,p in tests.items():
            hour=t.tz_convert("Europe/Stockholm").hour
            _,baseline,_=classify(ev,out,p,hour,{})
            if baseline:
                base_matched+=1
                bv=[actual[k].get(t,np.nan) for name in baseline for k in GROUPS[name] if k in actual]
                if any(pd.notna(v) for v in bv):
                    base_known+=1;base_operating+=int(any(pd.notna(v) and v>5 for v in bv))
            kind,tech,n=classify(ev,out,p,hour,{},residual[z].get(t))
            if not tech:continue
            matched+=1
            vals=[actual[k].get(t,np.nan) for name in tech for k in GROUPS[name] if k in actual]
            if "prognoos" in kind:conditioned+=1
            if any(pd.notna(v) for v in vals):
                active=int(any(pd.notna(v) and v>5 for v in vals))
                known+=1;operating+=active
                if "prognoos" in kind:cond_known+=1;cond_operating+=active
        report["validation"][z]={"price_periods":len(tests),"candidate_periods":matched,
                                 "actual_known":known,"at_least_one_operating":operating,
                                 "baseline_candidate_periods":base_matched,"baseline_actual_known":base_known,
                                 "baseline_operating":base_operating,"forecast_conditioned":conditioned,
                                 "forecast_actual_known":cond_known,"forecast_operating":cond_operating}
    # Reconstruct the UMM knowledge available before each day-ahead auction.
    # A failure is an explicit coverage gap, not an assertion of no outages.
    try:
        notices,umm_meta,umm_caps,unit_hist=prepare_umm(token,days,grid_for,ZONES,train_grid,raw,M,M["_marginal_xml_series"])
    except Exception as exc:
        print("UMM integration failed:",type(exc).__name__)
        notices={d:[] for d in days}
        umm_meta={d:{"complete":False,"error":type(exc).__name__} for d in days}
        umm_caps={};unit_hist={}
    report["umm"]=umm_meta
    for day in days:
        grid=grid_for(day); gas,eua=fuel_inputs(day); result={}
        zone_prices={z:price[z].reindex(grid) for z in ZONES}
        labels={}; umm_stats={}
        for z in ZONES:
            ev,out=profiles[z]; bands=cost_bands(z,day,gas,eua)
            baseline=raw.get((z,"actual"),{})
            cap=umm_caps.get((z,pd.Timestamp(day).year),{})
            zone_notices=[r for r in notices.get(day,[]) if r["zone"]==z]
            cache={}; labels[z]=[]; stats=Counter(); details={}
            for t,p in zone_prices[z].items():
                rr=interval_units(zone_notices,t)
                sig=tuple(sorted((r["eic"] or r["name"],r["code"] or "",r["loss"],
                                  r["available"] if r["available"] is not None else -1) for r in rr))
                current_ev,current_out=ev,out
                if rr:
                    stats["affected_periods"]+=1
                    if sig not in cache:
                        adjusted,d=constrain(baseline,rr,cap,unit_hist,train_grid)
                        # Refit with the affected units removed/limited, rather
                        # than just deleting the entire technology.
                        prof=events(price[z].reindex(train_grid),adjusted,residual[z]) if d["exact"] or d["clipped"] or d["blocked"] else (ev,out)
                        cache[sig]=(*prof,d)
                    current_ev,current_out,d=cache[sig]
                    if d["exact"] or d["clipped"] or d["blocked"]:stats["applied_periods"]+=1
                    if d["exact"]:stats["unit_history_periods"]+=1
                    if d["clipped"]:stats["capacity_ceiling_periods"]+=1
                    if d["unresolved"]:stats["unresolved_periods"]+=1
                    if d["blocked"]:stats["zero_capacity_periods"]+=1
                    for r in rr:
                        k=r["eic"] or r["name"]
                        item=details.setdefault(k,{"name":r["name"],"code":r["code"],"max_unavailable_mw":0,
                                                   "full_outage_periods":0,"url":r["url"]})
                        item["max_unavailable_mw"]=max(item["max_unavailable_mw"],r["loss"])
                        if r["available"]==0:item["full_outage_periods"]+=1
                label=classify(current_ev,current_out,p,t.tz_convert("Europe/Stockholm").hour,bands,residual[z].get(t))
                labels[z].append(label)
            umm_stats[z]={**stats,"units":list(details.values()),"feed_complete":umm_meta[day].get("complete",False),
                          "capacity_types":len(cap)}

        for z in ZONES:
            if not zone_prices[z].notna().any():continue
            zs=[b if a==z else a for a,b in EDGES if z in (a,b)]
            final=[]
            for i,(kind,tech,n) in enumerate(labels[z]):
                p=zone_prices[z].iloc[i]
                linked=[b for b in zs if b in zone_prices and pd.notna(p) and
                        pd.notna(zone_prices[b].iloc[i]) and abs(p-zone_prices[b].iloc[i])<=.01]
                # When local evidence absent, show a price-linked neighbour's
                # candidate explicitly, without claiming physical origin.
                if not tech and kind=="tõendeid vähe" and linked:
                    candidates={f"{k} ({b})" for b in linked for k in labels[b][i][1]
                                if labels[b][i][0] in ("kulu + reaktsioon","tootmisreaktsioon","kulu + prognoos + reaktsioon","prognoos + reaktsioon")}
                    if candidates:kind="seotud tsooni kandidaat";tech=sorted(candidates)
                final.append((kind,tech,n,bool(linked)))
            result[z]=summarize(final)
            result[z]["price_mean"]=round(float(zone_prices[z].mean()),2)
            result[z]["price_periods"]=int(zone_prices[z].notna().sum())
            result[z]["historical_events"]=len(profiles[z][0])
            result[z]["umm"]=umm_stats[z]
            result[z]["production_source"]=source[z]
            result[z]["residual_forecast_periods"]=int(residual[z].reindex(grid).notna().sum())
            result[z]["historic_price_periods"]=int(price[z].reindex(train_grid).notna().sum())
            result[z]["historic_production_periods"]=int(pd.DataFrame(raw.get((z,"actual"),{})).reindex(train_grid).notna().any(axis=1).sum())
        report["days"][day]=result
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    print({d:{z:(x["candidate_periods"],x["periods"]) for z,x in v.items()} for d,v in report["days"].items()})
    print(report["validation"])
if __name__=="__main__":main()
