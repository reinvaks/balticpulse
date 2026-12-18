"""BalticPulse chapter 3."""
import pandas as pd
import streamlit as st
import plotly.express as px
import fuel_data as fd

LABELS = {"petrol":"Bensiin 95", "diesel":"Diislikütus"}
COLORS = {"🇪🇪 Eesti":"#1579c4","🇱🇻 Läti":"#bd5348","🇱🇹 Leedu":"#168568","🇫🇮 Soome":"#8968be"}


@st.cache_data(ttl=1800, show_spinner=False)
def retail(day):
    return fd.daily()


@st.cache_data(ttl=21600, show_spinner=False)
def weekly():
    path = fd.ARCHIVE.with_name("fuel_weekly.csv")
    if path.exists():
        return pd.read_csv(path)
    return fd.weekly()


@st.cache_data(ttl=3600, show_spinner=False)
def world():
    return fd.collect(fd.SPOT, fd.spot_series)


@st.cache_data(ttl=900, show_spinner=False)
def contracts():
    return fd.collect(fd.FUT, lambda n: fd.parse_futures(fd.get(fd.INV+fd.FUT[n][0]),n))


def pump_table(day):
    st.subheader(f"Tanklahinnad · {day:%d.%m.%Y}")
    df = retail(day.isoformat())
    current = df[df.date == day.isoformat()].set_index("area").reindex(fd.COUNTRIES)
    if current.date.isna().any():
        missing = [fd.COUNTRIES[a] for a in current.index[current.date.isna()]]
        st.warning("Täna veel avaldamata või päring ebaõnnestus · " + ", ".join(missing))
    rows = current[list(LABELS)].rename(columns=LABELS).copy()
    rows.index = rows.index.map(fd.COUNTRIES)
    rows.index.name = "Riik"
    rows = rows.reset_index()
    for col, field in zip(st.columns(2), LABELS.values()):
        data = rows.dropna(subset=[field]).sort_values(field)
        with col:
            st.markdown(f"#### {field} · €/l")
            if data.empty:
                continue
            fig = px.bar(data, x=field, y="Riik", orientation="h", text=field,
                         color="Riik", color_discrete_map=COLORS)
            fig.update_traces(texttemplate="%{x:.3f}",textposition="outside",cliponaxis=False)
            fig.update_layout(height=200, margin=dict(t=8,b=5,l=0,r=10),showlegend=False)
            fig.update_xaxes(visible=False,range=[0,data[field].max()*1.32])
            fig.update_yaxes(title=None,categoryorder="array", categoryarray=data.Riik.tolist(), autorange="reversed")
            st.plotly_chart(fig,use_container_width=True)
    st.dataframe(rows.style.format({f:"{:.3f}" for f in LABELS.values()},na_rep="—"),
                 hide_index=True,use_container_width=True)
    st.caption("XYdata avaldatud tanklakettide hinnad eurodes liitri kohta. Valim erineb riigiti ja konkreetse tankla hind võib erineda.")
    st.caption("XYdata · " + " · ".join(f"[{a}]({fd.DAILY[a][0]})" for a in fd.DAILY))


def history(day, compact=False):
    st.subheader("Tanklahindade ajalugu · €/l")
    mode = "Nädal" if compact else st.radio("Andmesari", ["Nädal","Päev"], horizontal=True)
    if mode == "Nädal":
        try:
            df = weekly()
        except Exception:
            st.warning("Euroopa Komisjoni hinnaseeriat ei õnnestunud laadida.")
            return
        st.caption("[Euroopa Komisjoni Weekly Oil Bulletin](" + fd.EC + ") · maksudega tarbijahinnad, üks vaatlus nädalas. Alghinnad €/1000 l on jagatud tuhandega.")
    else:
        df = retail(day.isoformat())
        st.caption("XYdata · BalticPulse’i päevahindade arhiiv alates 18.12.2026. Puuduvaid päevi ei täideta.")
    if df.empty:
        st.info("Andmed puuduvad.")
        return
    df = df.copy()
    df["date"] = pd.to_datetime(df.date)
    period = "Aasta algusest" if compact else st.selectbox("Periood", ["30 päeva", "Aasta algusest", "1 aasta","5 aastat","Kogu ajalugu"],index=2)
    now = pd.Timestamp(day)
    cutoff = {"30 päeva":now-pd.Timedelta(days=29),"Aasta algusest":now.replace(month=1,day=1),
              "1 aasta":now-pd.DateOffset(years=1),"5 aastat":now-pd.DateOffset(years=5),"Kogu ajalugu":df.date.min()}[period]
    areas = list(fd.COUNTRIES) if compact else st.multiselect("Riigid",list(fd.COUNTRIES),default=list(fd.COUNTRIES),format_func=fd.COUNTRIES.get)
    df = df[df.date.between(cutoff,now) & df.area.isin(areas)].copy()
    if df.empty:
        st.info("Valitud perioodil või valitud riikides andmeid pole.")
        return
    df["Riik"] = df.area.map(fd.COUNTRIES)
    st.caption(f"Vaatlused {df.date.min():%d.%m.%Y} – {df.date.max():%d.%m.%Y}")
    for (field,title), panel in zip(LABELS.items(),st.columns(2)):
        with panel:
            fig = px.line(df, x="date",y=field,color="Riik",color_discrete_map=COLORS,
                          markers=df.date.nunique()<55, title=title,labels={"date":"","Riik":"","petrol":"€/l","diesel":"€/l"})
            fig.update_layout(height=345,legend=dict(orientation="h"),hovermode="x unified")
            st.plotly_chart(fig,use_container_width=True)
    table = df.rename(columns={"date":"Kuupäev",**LABELS})[["Kuupäev","Riik",*LABELS.values()]].sort_values("Kuupäev",ascending=False)
    table["Kuupäev"] = table["Kuupäev"].dt.strftime("%d.%m.%Y")
    st.dataframe(table.style.format({f:"{:.3f}" for f in LABELS.values()},na_rep="—"),hide_index=True,use_container_width=True,height=250)


def global_prices(compact=False):
    st.subheader("Maailmaturuhinnad · hetketehingud")
    with st.spinner("Laadin EIA viimaseid avaldatud hindu…"):
        series = world()
    for col, name in zip(st.columns(4), fd.SPOT):
        values = series.get(name)
        unit = "USD/bbl" if name in ("WTI","Brent") else "USD/gal"
        if values is None or values.empty:
            col.metric(name,"—")
            continue
        col.metric(name, f"{values.iloc[-1]:.3f}" if unit=="USD/gal" else f"{values.iloc[-1]:.2f}")
        col.caption(f"{unit} · {values.index[-1]:%d.%m.%Y}")
    st.caption("USA EIA · Brent ja WTI barreli kohta. New Yorgi sadama tavabensiin ja ülimadala väävlisisaldusega diisel USA galloni kohta. Näidatud on viimase avaldatud kauplemispäeva hind.")
    if not compact and series:
        period = st.radio("Periood",["3 kuud","1 aasta","5 aastat"],horizontal=True,index=1)
        for group,unit in [(list(fd.SPOT)[:2],"USD/bbl"),(list(fd.SPOT)[2:],"USD/gal")]:
            data = [series[k] for k in group if k in series]
            if not data:
                continue
            t = pd.concat(data,axis=1).sort_index()
            t = t[t.index>=t.index.max()-pd.DateOffset(months={"3 kuud":3,"1 aasta":12,"5 aastat":60}[period])]
            fig = px.line(t,labels={"date":"Kuupäev","value":unit,"variable":""})
            st.plotly_chart(fig,use_container_width=True)
            st.dataframe(t.sort_index(ascending=False).style.format(precision=3,na_rep="—"),height=210,use_container_width=True)
    st.caption("EIA · "+" · ".join(f"[{name}]({fd.EIA+code}.xls)" for name,code in fd.SPOT.items()))


def futures(brent):
    st.subheader("Vedelkütuste futuurid")
    st.caption("Tarnejärk 1 on lähim leping. Järgmised punktid tähistavad hilisemaid tarneid. Hinnad võivad olla viitega ja lepingute viimased tehingud toimuda eri ajal.")
    with st.spinner("Laadin futuuride hindu…"):
        result = contracts()
    for name,title in [("ICE gasoil","Euroopa madala väävlisisaldusega gaasiõli · ICE"),("RBOB","USA RBOB-bensiin · NYMEX")]:
        slug,_,unit = fd.FUT[name]
        st.markdown("#### "+title)
        df = result.get(name)
        if df is None or df.empty:
            st.info("Lepingute hinnad pole praegu saadaval.")
        else:
            fig = px.line(df,x="Tarnejärk",y=unit,markers=True,hover_data=["Tähis","Hinna aeg Eestis"])
            fig.update_xaxes(dtick=1)
            fig.update_layout(height=285,margin=dict(t=10))
            st.plotly_chart(fig,use_container_width=True)
            st.dataframe(df.style.format({unit:"{:.4f}" if name=="RBOB" else "{:.2f}"}),hide_index=True,use_container_width=True)
        st.caption(f"[Investing.com]({fd.INV+slug}) · {unit}. Need on hulgiturulepingud. Tanklahind sõltub ka maksudest, vahetuskursist ja turustuskuludest.")
    st.markdown("#### Brent · ICE Futures Europe")
    if brent.empty:
        st.info("Brenti futuurihinnad puuduvad.")
        return
    b = brent.sort_values("delivery_start").copy()
    b["Aeg Eestis"] = pd.to_datetime(b.get("observed_at", pd.Series(pd.NaT, index=b.index)),utc=True,errors="coerce").dt.tz_convert(fd.TZ).dt.strftime("%d.%m.%Y %H:%M")
    fig = px.line(b,x="delivery_start",y="last",markers=True,labels={"delivery_start":"Tarnekuu","last":"USD/bbl"})
    st.plotly_chart(fig,use_container_width=True)
    st.dataframe(b[["contract","last","Aeg Eestis"]].rename(columns={"contract":"Tarnekuu","last":"USD/bbl","Aeg Eestis":"Kogutud Eesti aja järgi"}),hide_index=True,use_container_width=True)
    st.caption("[ICE Brent](https://www.ice.com/products/219/Brent-Crude-Futures/data) · viitega noteeringud.")


def render(route,brent):
    day = pd.Timestamp.now(tz=fd.TZ).date()
    if route in ("kytused","tanklahinnad"):
        pump_table(day)
    if route in ("kytused","maailmaturg"):
        global_prices(route=="kytused")
    if route in ("kytused","kytuseajalugu"):
        history(day,route=="kytused")
    if route=="kytusefutuurid":
        futures(brent)
