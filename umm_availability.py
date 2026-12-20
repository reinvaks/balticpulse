"""Nord Pool UMM as-of auction, with unit-specific ENTSO-E validation.

Do not mistake absent UMM coverage for availability. A68 is nominal
capacity, hence nominal minus notified outages is only an optimistic ceiling.
A73 removes/limits a particular unit's historical output where identifiable.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict, Counter
import re
import xml.etree.ElementTree as ET
import pandas as pd
import requests
from umm_client import UMM_API, normalize_message

FUEL_NAMES={"biomass":"B01","fossil brown coal lignite":"B02","brown coal lignite":"B02",
            "brown coal":"B02","lignite":"B02","fossil coal derived gas":"B03",
            "fossil gas":"B04","natural gas":"B04","gas":"B04","fossil hard coal":"B05",
            "hard coal":"B05","fossil oil":"B06","oil":"B06","fossil oil shale":"B07","oil shale":"B07",
            "fossil peat":"B08","peat":"B08","geothermal":"B09","hydro pumped storage":"B10",
            "pumped storage":"B10","hydro water reservoir":"B12","hydro reservoir":"B12",
            "nuclear":"B14","waste":"B17","energy storage":"B25","battery storage":"B25"}
def norm(v):
    return re.sub(r"[^a-z0-9]+"," ",str(v or "").casefold()).strip()
def stamp(v):
    return pd.to_datetime(v,utc=True,errors="coerce")
def number(v):
    try:
        x=float(v)
        return x if 0<=x<1e6 else None
    except (TypeError,ValueError):return None
def first(obj,*keys):
    return next((obj[k] for k in keys if obj.get(k) not in (None,"")),None)
def auction_cutoff(day):
    # Local Central European market clock, D-1 noon; DST preserved.
    prior=(pd.Timestamp(day)-pd.Timedelta(days=1)).date()
    return pd.Timestamp(f"{prior} 12:00",tz="Europe/Stockholm").tz_convert("UTC")
def messages(grid):
    rows=[]; total=None
    for page in range(10):
        try:
            r=requests.get(UMM_API,params={"EventStartDate":grid[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "EventStopDate":(grid[-1]+pd.Timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "IncludeOutdated":"true","Limit":1000,"Skip":page*1000},timeout=(5,25))
            r.raise_for_status(); p=r.json(); items=p["items"]; total=int(p["total"])
            if not isinstance(items,list):raise ValueError("items")
            rows.extend(items)
            if len(rows)>=total:return rows,True
            if not items:break
        except Exception:return rows,False
    return rows,False
def active_asof(rows,cutoff):
    versions={}; after=missing=0
    for r in rows:
        try:m=normalize_message(r)
        except Exception:continue
        t=stamp(first(r,"publicationDate","publicationTime","published"))
        if pd.isna(t) or not m["message_id"]:missing+=1;continue
        if t>cutoff:after+=1;continue
        key=m["message_id"]
        try:ver=int(m["version"])
        except (ValueError,TypeError):ver=-1
        rank=(t,ver)
        if key not in versions or rank>versions[key][0]:versions[key]=(rank,r,m)
    out=[]
    for _,r,m in versions.values():
        status=norm(r.get("eventStatus"))
        if status in ("3","cancelled","canceled","dismissed","withdrawn") or r.get("cancellationReason"):continue
        out.append((r,m))
    return out,after,missing
def parse_notices(rows,grid,cutoff,zones):
    active,after,missing=active_asof(rows,cutoff)
    reverse={v:k for k,v in zones.items()}
    out=[]; unknown=Counter()
    for r,m in active:
        for kind in ("productionUnits","generationUnits"):
            for u in r.get(kind) or []:
                z=first(u,"areaName")
                if z not in zones:z=reverse.get(first(u,"areaEic","areaEIC"))
                if z not in zones:continue
                name=str(first(u,"name","productionUnitName") or "").strip()
                parent=str(u.get("productionUnitName") or "").strip()
                eic=str(first(u,"eic","eicCode","unitEic","unitEIC","generationUnitEic","productionUnitEic","assetEic") or "").strip().upper()
                # Allow exact EIC matching only, not a string that happens to be a name.
                if len(eic)!=16:eic=""
                if not name and not eic:continue
                nominal=number(u.get("installedCapacity"))
                fuel=u.get("fuelType")
                if isinstance(fuel,dict):fuel=first(fuel,"name","code","value")
                code=str(fuel or "").upper()
                if not re.fullmatch(r"B\d\d",code):code=FUEL_NAMES.get(norm(fuel))
                for p in u.get("timePeriods") or []:
                    a,b=stamp(p.get("eventStart")),stamp(p.get("eventStop"))
                    if pd.isna(a) or pd.isna(b) or b<=grid[0] or a>=grid[-1]+pd.Timedelta(minutes=15):continue
                    loss,avail=number(p.get("unavailableCapacity")),number(p.get("availableCapacity"))
                    if loss is None and nominal is not None and avail is not None and avail<=nominal:loss=nominal-avail
                    if avail is None and nominal is not None and loss is not None and loss<=nominal:avail=nominal-loss
                    if loss is None or loss<=0:continue
                    if nominal is not None and (loss>nominal+.1 or (avail is not None and abs(nominal-loss-avail)>1)):continue
                    out.append(dict(zone=z,name=name,parent=parent,eic=eic,code=code,nominal=nominal,
                                    available=avail,loss=loss,start=a,end=b,kind=kind,
                                    url=m["source_url"],fuel=str(fuel)))
    return out,{"messages":len(rows),"asof_messages":len(active),"after_cutoff":after,"missing_publication_or_id":missing}
def xml_request(token,params,a,b):
    try:
        r=requests.get("https://web-api.tp.entsoe.eu/api",params={**params,"securityToken":token,
                        "periodStart":a.strftime("%Y%m%d%H%M"),"periodEnd":b.strftime("%Y%m%d%H%M")},timeout=(4,15))
        if r.status_code==200:return ET.fromstring(r.text)
    except Exception:pass
    return None
def unit_ids(ts):
    ids=set()
    for tag in ("{*}registeredResource.mRID",".//{*}PowerSystemResources/{*}mRID"):
        for x in ts.findall(tag):
            if x.text and len(x.text.strip())==16:ids.add(x.text.strip().upper())
    return ids
def registry(token,domain,year):
    a=pd.Timestamp(year=year,month=1,day=1,tz="Europe/Stockholm").tz_convert("UTC")
    b=(a.tz_convert("Europe/Stockholm")+pd.DateOffset(years=1)).tz_convert("UTC")
    root=xml_request(token,dict(documentType="A71",processType="A33",in_Domain=domain),a,b)
    out={}
    if root is None:return out
    for ts in root.findall(".//{*}TimeSeries"):
        code=ts.findtext(".//{*}psrType")
        if not code:continue
        name=ts.findtext(".//{*}PowerSystemResources/{*}name") or ts.findtext("{*}registeredResource.name") or ""
        for eic in unit_ids(ts):
            row=(code,name)
            if eic not in out:out[eic]=row
            elif out[eic]!=row:out[eic]=None
    return {k:v for k,v in out.items() if v}
def capacity(token,domain,year,request):
    a=pd.Timestamp(year=year,month=1,day=1,tz="Europe/Stockholm").tz_convert("UTC")
    b=(a.tz_convert("Europe/Stockholm")+pd.DateOffset(years=1)).tz_convert("UTC")
    r=request(token,dict(documentType="A68",processType="A33",in_Domain=domain),a,b)
    return {k:float(v.iloc[0]) for k,v in r.items() if len(v) and v.notna().all() and v.nunique()==1 and v.iloc[0]>=0}
def unit_output(token,domain,eic,code,start,end,parse):
    parts=[]; a=start
    while a<end:
        b=min(a+pd.Timedelta(days=7),end); grid=pd.date_range(a,b,freq="15min",inclusive="left")
        root=xml_request(token,dict(documentType="A73",processType="A16",in_Domain=domain,registeredResource=eic),a,b)
        if root is not None:
            series=[ts for ts in root.findall(".//{*}TimeSeries") if eic in unit_ids(ts) and ts.findtext(".//{*}psrType")==code]
            if series:
                node=ET.Element("root")
                for ts in series:node.append(ts)
                p=parse(ET.tostring(node,encoding="unicode"),grid).get(code)
                if p is not None:parts.append(p)
        a=b
    return pd.concat(parts).sort_index() if parts else pd.Series(dtype=float)
def resolve(rows,registries):
    for r in rows:
        rr=registries.get(r["zone"],{})
        exact=rr.get(r["eic"])
        if not exact and r["name"]:
            hits=[(k,v) for k,v in rr.items() if norm(v[1])==norm(r["name"]) and norm(v[1])]
            if len(hits)==1:
                r["eic"],exact=hits[0]
        if exact:
            if r["code"] and r["code"]!=exact[0]:
                r["code"]=None;r["conflict"]=True;continue
            r["code"]=exact[0]
            r["verified_id"]=True
        else:r["verified_id"]=False
    return rows
def interval_units(rows,t):
    # Only use a limit for the full delivery interval. Latest revision selected
    # beforehand. Overlapping messages for one unit: max loss, never add.
    by={}
    for r in rows:
        if not (r["start"]<=t and r["end"]>=t+pd.Timedelta(minutes=15)):continue
        key=(r["zone"],r["eic"] or norm(r["parent"]+" "+r["name"]))
        if key not in by or r["loss"]>by[key]["loss"]:by[key]=r
    # Parent station and child generation units can overlap. If overlapping,
    # use whichever represents the larger loss, not the sum of both levels.
    xx=list(by.values()); out=[]
    for r in xx:
        if r["kind"]=="productionUnits":
            children=[c for c in xx if c["kind"]=="generationUnits" and c["parent"]
                       and norm(c["parent"])==norm(r["name"]) and c["zone"]==r["zone"]]
            if children and sum(c["loss"] for c in children)>=r["loss"]:continue
        else:
            parents=[p for p in xx if p["kind"]=="productionUnits" and r["parent"] and norm(p["name"])==norm(r["parent"]) and p["zone"]==r["zone"]]
            siblings=[c for c in xx if c["kind"]=="generationUnits" and c["zone"]==r["zone"] and norm(c["parent"])==norm(r["parent"])]
            if parents and max(p["loss"] for p in parents)>sum(c["loss"] for c in siblings):continue
        out.append(r)
    return out
def constrain(raw,rows,caps,unit_hist,grid):
    """Return historical series revised by target interval's availability."""
    adjusted={k:v.reindex(grid).copy() for k,v in raw.items()}
    losses=defaultdict(float); exact=0; clipped=0; unresolved=0
    for r in rows:
        code=r["code"]; cap=caps.get(code); original=raw.get(code)
        if not code or original is None:
            unresolved+=1;continue
        if cap is not None and original.notna().any() and original.max()>cap*1.10+25:cap=None
        if cap is not None:losses[code]+=r["loss"]
        u=unit_hist.get((r["zone"],r["eic"]))
        if u is not None and r["available"] is not None:
            u=u.reindex(grid); total=adjusted[code]
            good=u.notna()&total.notna()&u.ge(0)&u.le(total+5)
            if good.mean()>=.95:
                adjusted[code]=(total-(u-r["available"]).clip(lower=0)).clip(lower=0).where(good)
                exact+=1;continue
        if cap is None:unresolved+=1
        else:clipped+=1
    blocked=set()
    for code,loss in losses.items():
        if loss>caps[code]+1:
            unresolved+=1
            continue  # inconsistent nominal capacity: never infer a complete shutdown
        limit=max(0,caps[code]-loss)
        original=raw[code]
        if original.notna().any() and original.max()>caps[code]*1.10+25:continue
        # Nominal minus notified loss is an upper bound, not a forecast.
        adjusted[code]=adjusted[code].clip(upper=limit)
        if limit<=.01:blocked.add(code)
    return adjusted,{"exact":exact,"clipped":clipped,"unresolved":unresolved,"blocked":sorted(blocked)}
def prepare(token,days,grid_for,zones,train_grid,raw,model,parse):
    results={}; allrows=[]; summary={}
    for day in days:
        grid=grid_for(day); rows,complete=messages(grid)
        notices,stats=parse_notices(rows,grid,auction_cutoff(day),zones)
        stats.update(complete=complete,cutoff=auction_cutoff(day).isoformat(),
                     production_segments=len(notices))
        results[day]=notices if complete else []; allrows.extend(results[day]); summary[day]=stats
    affected=sorted({(r["zone"],pd.Timestamp(day).year) for day,rr in results.items() for r in rr})
    regs={}; caps={}
    with ThreadPoolExecutor(max_workers=8) as pool:
        rr={(z,y):pool.submit(registry,token,zones[z],y) for z,y in affected}
        cc={(z,y):pool.submit(capacity,token,zones[z],y,model["_marginal_entsoe_request"]) for z,y in affected}
        for k,f in rr.items():regs[k]=f.result()
        for k,f in cc.items():caps[k]=f.result()
    for day,rr in results.items():resolve(rr,{z:regs.get((z,pd.Timestamp(day).year),{}) for z in zones})
    # Prioritize large full outages; bounded additional API traffic.
    best={}
    for r in sorted(allrows,key=lambda r:(r["available"]==0,r["loss"]),reverse=True):
        if r.get("verified_id") and r["code"] and r["available"] is not None and r["eic"]:
            best.setdefault((r["zone"],r["eic"]),r)
    selected=list(best.items())[:32]
    hist={}
    with ThreadPoolExecutor(max_workers=8) as pool:
        f={k:pool.submit(unit_output,token,zones[r["zone"]],r["eic"],r["code"],train_grid[0],
                         train_grid[-1]+pd.Timedelta(minutes=15),parse) for k,r in selected}
        for k,x in f.items():
            s=x.result()
            if not s.empty:hist[k]=s
    for day,rr in results.items():
        summary[day]["mapped_segments"]=sum(bool(r["code"]) for r in rr)
        summary[day]["unmapped_fuels"]=dict(Counter(r["fuel"] for r in rr if not r["code"]))
        summary[day]["unit_history_available"]=len(hist)
        summary[day]["unit_history_query_limit"]=32
    return results,summary,caps,hist
