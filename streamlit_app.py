"""Smarter Tanken – günstigste Tankstellen und Ladesäulen in deiner Nähe.

Datenquellen:
  - Tankerkönig.de (CC BY 4.0) – https://creativecommons.tankerkoenig.de  (Spritpreise)
  - OpenStreetMap: Nominatim/Photon/Open-Meteo (Ortssuche), Overpass (Ladesäulen)
    © OpenStreetMap-Mitwirkende
Start: streamlit run streamlit_app.py
"""
import html
import json
import math
import os
import random
import time
from datetime import datetime

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------
THI = (48.7666, 11.4337)  # THI Ingolstadt (Standardstandort)
DEFAULT_RADIUS_KM = 5
EV_MAX_RADIUS_KM = 10  # größere Radien überlasten die kostenlose Overpass-API
HIST, FAVS = "price_history.csv", "favorites.json"
SUPERPLUS_AUFSCHLAG = 0.10  # Tankerkönig liefert kein Super Plus -> Schätzung: E5 + 0,10 €
FUELS = {
    "Diesel": "diesel",
    "Super E5": "e5",
    "Super E10": "e10",
    "Super Plus (Schätzung)": "superplus",
    "EV (Ladesäulen)": "ev",
}
UA = {"User-Agent": "SmarterTanken-Uni-Projekt/1.0 (Hochschulprojekt)"}
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
# Offline-Notlösung, falls alle Ortssuch-Dienste gleichzeitig ausfallen
CITIES = {
    "ingolstadt": (48.7651, 11.4237), "münchen": (48.1351, 11.5820), "muenchen": (48.1351, 11.5820),
    "berlin": (52.5200, 13.4050), "hamburg": (53.5511, 9.9937), "köln": (50.9375, 6.9603),
    "frankfurt": (50.1109, 8.6821), "stuttgart": (48.7758, 9.1829), "düsseldorf": (51.2277, 6.7735),
    "nürnberg": (49.4521, 11.0767), "regensburg": (49.0134, 12.1016), "augsburg": (48.3705, 10.8978),
    "leipzig": (51.3397, 12.3731), "dresden": (51.0504, 13.7373), "hannover": (52.3759, 9.7320),
    "bremen": (53.0793, 8.8017),
}
COLS = ["id", "Tankstelle", "Marke", "Adresse", "km", "Preis", "offen", "Info", "Leistung", "lat", "lon"]

st.set_page_config(page_title="Smarter Tanken", page_icon="⛽", layout="wide")


def _stretch():
    """Neuere Streamlit-Versionen: width='stretch'; ältere: use_container_width=True."""
    try:
        major, minor = (int(x) for x in st.__version__.split(".")[:2])
        return {"width": "stretch"} if (major, minor) >= (1, 50) else {"use_container_width": True}
    except Exception:
        return {"use_container_width": True}


STRETCH = _stretch()


# ---------------------------------------------------------------------------
# Hilfsfunktionen
# ---------------------------------------------------------------------------
def get_key():
    try:
        k = st.secrets.get("TANKERKOENIG_KEY", "")
    except Exception:
        k = ""
    return API_KEY or k or os.getenv("TANKERKOENIG_KEY", "")


def dist_km(a, b, c, d):
    """Luftlinie in km (Haversine)."""
    p = math.pi / 180
    x = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


def nav_url(lat, lon):
    """Navigations-Link: öffnet auf dem Handy die Navi-App, am Rechner die Routenplanung."""
    return f"https://www.google.com/maps/dir/?api=1&destination={lat},{lon}&travelmode=driving"


def load_favs():
    try:
        with open(FAVS, encoding="utf-8") as f:
            return [x for x in json.load(f) if isinstance(x, str)]
    except Exception:
        return []


def save_favs(favs):
    try:
        with open(FAVS, "w", encoding="utf-8") as f:
            json.dump(favs, f, ensure_ascii=False)
    except OSError:
        pass  # z. B. schreibgeschütztes Dateisystem beim Hosting


# ---------- Ortssuche (mehrere Dienste als Ausfallsicherung) ----------
def _geo_nominatim(q):
    r = requests.get("https://nominatim.openstreetmap.org/search", headers=UA, timeout=8,
                     params=dict(q=q, format="json", limit=1, countrycodes="de,at,ch"))
    r.raise_for_status()
    res = r.json()
    return (float(res[0]["lat"]), float(res[0]["lon"]), res[0]["display_name"]) if res else None


def _geo_photon(q):
    r = requests.get("https://photon.komoot.io/api/", headers=UA, timeout=8, params=dict(q=q, limit=1))
    r.raise_for_status()
    feats = r.json().get("features", [])
    if not feats:
        return None
    lon, lat = feats[0]["geometry"]["coordinates"]
    p = feats[0].get("properties", {})
    name = ", ".join(str(x) for x in [p.get("name"), p.get("postcode"), p.get("city"), p.get("country")] if x)
    return float(lat), float(lon), name or q


def _geo_openmeteo(q):
    r = requests.get("https://geocoding-api.open-meteo.com/v1/search", headers=UA, timeout=8,
                     params=dict(name=q, count=1, language="de", format="json"))
    r.raise_for_status()
    res = r.json().get("results")
    if not res:
        return None
    x = res[0]
    name = ", ".join(str(v) for v in [x.get("name"), x.get("admin1"), x.get("country")] if v)
    return float(x["latitude"]), float(x["longitude"]), name


@st.cache_data(ttl=86400, show_spinner="Ort wird gesucht …")
def geocode(query):
    """Stadt, Adresse oder PLZ -> (lat, lon, Name). None = nicht gefunden; Exception = Dienste nicht erreichbar."""
    found_nothing = False
    for fn in (_geo_nominatim, _geo_photon, _geo_openmeteo):
        try:
            res = fn(query)
            if res:
                return res
            found_nothing = True
        except Exception:
            continue  # nächster Dienst
    city = CITIES.get(query.strip().lower())
    if city:
        return city[0], city[1], query.strip().title()
    if found_nothing:
        return None
    raise RuntimeError("Die Ortssuche ist gerade nicht erreichbar – bitte gleich nochmal versuchen "
                       "oder die Koordinaten manuell eintragen.")


# ---------- Datenabruf ----------
def demo_data(lat, lng):
    random.seed(7)
    out = []
    for i, n in enumerate(["Demo Aral", "Demo Shell", "Demo Jet", "Demo Esso", "Demo Agip", "Demo Total"]):
        la, lo = lat + random.uniform(-.03, .03), lng + random.uniform(-.045, .045)
        base = 1.70 + random.uniform(-.1, .1)
        out.append(dict(id=f"demo{i}", name=n, brand=n.split()[1], street="Musterstr.", houseNumber=str(i + 1),
                        postCode=85049, place="Ingolstadt", lat=la, lng=lo, dist=dist_km(lat, lng, la, lo),
                        diesel=round(base - .12, 3), e5=round(base + .05, 3), e10=round(base, 3),
                        isOpen=i != 3))
    return out


@st.cache_data(ttl=300, show_spinner="Preise werden geladen …")
def fetch(lat, lng, key, rad):
    r = requests.get("https://creativecommons.tankerkoenig.de/json/list.php", timeout=15,
                     params=dict(lat=lat, lng=lng, rad=rad, sort="dist", type="all", apikey=key))
    r.raise_for_status()
    d = r.json()
    if not d.get("ok"):
        raise RuntimeError(d.get("message", "API-Fehler"))
    stations = d.get("stations", [])
    try:  # Preisverlauf mitschreiben (nur bei echtem Abruf, nicht aus dem Cache)
        rows = pd.DataFrame([dict(ts=datetime.now().isoformat(timespec="seconds"), id=s["id"], name=s["name"],
                                  diesel=s.get("diesel"), e5=s.get("e5"), e10=s.get("e10")) for s in stations])
        if not rows.empty:
            rows.to_csv(HIST, mode="a", header=not os.path.exists(HIST), index=False)
    except Exception:
        pass
    return stations


@st.cache_data(ttl=600, show_spinner="Ladesäulen werden geladen …")
def fetch_ev(lat, lng, rad):
    """Ladesäulen über die Overpass-API (OpenStreetMap). Preise sind dort nicht verfügbar."""
    q = f'[out:json][timeout:20];node["amenity"="charging_station"](around:{rad * 1000},{lat},{lng});out;'
    data, last_err = None, None
    for attempt in range(2):  # öffentliche Server sind oft überlastet (502/504) -> Mirrors durchprobieren
        for url in OVERPASS_URLS:
            try:
                r = requests.post(url, data={"data": q}, headers=UA, timeout=25)
                r.raise_for_status()
                data = r.json()
                break
            except Exception as e:
                last_err = e
        if data is not None:
            break
        time.sleep(1.5)
    if data is None:
        raise RuntimeError("Die Ladesäulen-Server (OpenStreetMap) sind gerade überlastet. "
                           f"Bitte in einer Minute erneut versuchen. ({last_err})")
    out = []
    for e in data.get("elements", []):
        t = e.get("tags", {})
        sockets = [k.split(":", 2)[1].replace("_", " ").title() for k in t
                   if k.startswith("socket:") and k.count(":") == 1]
        if t.get("charging_station:output"):
            power = t["charging_station:output"]
        elif t.get("capacity"):
            power = f'{t["capacity"]} Ladepunkte'
        else:
            power = "–"
        out.append(dict(
            id=f'ev{e["id"]}',
            Tankstelle=t.get("name") or t.get("operator") or "Ladesäule",
            Marke=t.get("operator") or t.get("network") or "",
            Adresse=" ".join(x for x in [t.get("addr:street", ""), t.get("addr:housenumber", "")] if x)
                    or "Adresse unbekannt",
            km=round(dist_km(lat, lng, e["lat"], e["lon"]), 2),
            Preis=None, offen=True, Info=", ".join(sockets) or "–", Leistung=power,
            lat=e["lat"], lon=e["lon"]))
    return out


def price_of(s, fuel):
    """Preis eines Kraftstoffs; False/None/0 (geschlossen oder nicht geführt) -> None."""
    v = s.get("e5") if fuel == "superplus" else s.get(fuel)
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        return round(v + SUPERPLUS_AUFSCHLAG, 3) if fuel == "superplus" else float(v)
    return None


# ---------- Karte ----------
def leaflet_map(rows, selected, center, height=480):
    """Leaflet-Karte: Auswahl wird herangezoomt, das Popup enthält den Navigations-Button."""
    pts = []
    for i, r in enumerate(rows):
        preis = f'<br>Preis: <b>{r["Preis"]:.3f} €</b>' if pd.notna(r.get("Preis")) else ""
        extra = ""
        if r.get("Info") and r["Info"] != "–":
            extra += f'<br>Anschlüsse: {html.escape(str(r["Info"]))}'
        if r.get("Leistung") and r["Leistung"] != "–":
            extra += f'<br>Leistung: {html.escape(str(r["Leistung"]))}'
        popup = (f'<b>{html.escape(str(r["Tankstelle"]))}</b><br>{html.escape(str(r["Adresse"]))}{preis}{extra}'
                 f'<br><a href="{nav_url(r["lat"], r["lon"])}" target="_blank" rel="noopener" '
                 f'style="display:inline-block;margin-top:6px;padding:6px 10px;background:#1a73e8;color:#fff;'
                 f'border-radius:6px;text-decoration:none;font-weight:600">🧭 Navigation starten</a>')
        pts.append(dict(lat=r["lat"], lon=r["lon"], popup=popup, sel=(i == selected)))
    data = json.dumps(pts).replace("</", "<\\/")
    page = f"""
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<div id="map" style="height:{height}px;border-radius:10px"></div>
<script>
const pts = {data};
const center = {json.dumps(list(center))};
const map = L.map('map').setView(center, 13);
L.tileLayer('https://tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',
  {{maxZoom: 19, attribution: '© OpenStreetMap-Mitwirkende'}}).addTo(map);
L.circleMarker(center, {{radius: 6, color: '#d93025', fillOpacity: 0.9}}).addTo(map).bindTooltip('Suchort');
let selMarker = null;
pts.forEach(p => {{
  const m = L.marker([p.lat, p.lon]).addTo(map).bindPopup(p.popup);
  if (p.sel) selMarker = m;
}});
if (selMarker) {{
  map.setView(selMarker.getLatLng(), 16);
  selMarker.openPopup();
}} else if (pts.length) {{
  map.fitBounds(pts.map(p => [p.lat, p.lon]), {{padding: [30, 30]}});
}}
</script>"""
    components.html(page, height=height + 10)


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------
st.sidebar.title("⛽ Smarter Tanken")
API_KEY = st.sidebar.text_input(
    "Tankerkönig API-Key",
    type="password",
    key="tankerkoenig_api_key",
    help="Optional. Wird an den App-Server übertragen und für Tankerkönig-Abfragen verwendet.",
)
fuel_label = st.sidebar.radio("Kraftstoff", list(FUELS))
fuel = FUELS[fuel_label]
is_ev = fuel == "ev"
radius = st.sidebar.slider("Umkreis (km)", 1, 25, DEFAULT_RADIUS_KM)
sort_by = st.sidebar.radio("Sortieren nach", ["Preis", "Entfernung"], horizontal=True, disabled=is_ev)
only_open = st.sidebar.checkbox("Nur geöffnete Tankstellen", True, disabled=is_ev)

st.sidebar.markdown("**Standort**")
place_query = st.sidebar.text_input("Stadt, Adresse oder PLZ", value="Ingolstadt",
                                    help="Jeden beliebigen Ort eingeben, z. B. „München“, „Hamburg“ oder „85049“.")
lat, lng, place_name = THI[0], THI[1], "THI Ingolstadt"
if place_query.strip() and place_query.strip().lower() != "ingolstadt":
    try:
        g = geocode(place_query.strip())
        if g:
            lat, lng, place_name = g
        else:
            st.sidebar.error("Ort nicht gefunden – es wird der Standardstandort verwendet.")
    except Exception as e:
        st.sidebar.error(f"Ortssuche fehlgeschlagen: {e}")
with st.sidebar.expander("Koordinaten manuell anpassen"):
    lat = st.number_input("Breitengrad", value=float(lat), format="%.4f")
    lng = st.number_input("Längengrad", value=float(lng), format="%.4f")
try:  # optional: Browser-Standort (pip install streamlit-geolocation)
    from streamlit_geolocation import streamlit_geolocation
    with st.sidebar:
        st.markdown("*oder aktuellen Standort verwenden:*")
        loc = streamlit_geolocation()
    if loc and loc.get("latitude"):
        lat, lng, place_name = loc["latitude"], loc["longitude"], "Dein Standort"
except ImportError:
    pass
st.sidebar.caption(f"📍 {place_name}")
st.sidebar.caption("Daten: Tankerkönig.de (CC BY 4.0), © OpenStreetMap-Mitwirkende")

# ---------------------------------------------------------------------------
# Daten laden
# ---------------------------------------------------------------------------
eff_radius = min(radius, EV_MAX_RADIUS_KM) if is_ev else radius
if is_ev:
    try:
        rows = fetch_ev(lat, lng, eff_radius)
    except Exception as e:
        st.error(f"Ladesäulen konnten nicht geladen werden: {e}")
        rows = []
else:
    try:
        stations = fetch(lat, lng, get_key(), radius)
    except Exception as e:
        st.error(f"Abruf fehlgeschlagen: {e} – es werden Demo-Daten angezeigt.")
        stations = demo_data(lat, lng)
    rows = [dict(id=s["id"], Tankstelle=s["name"], Marke=s.get("brand"),
                 Adresse=f'{s.get("street", "")} {s.get("houseNumber", "")}, {s.get("place", "")}'.strip(" ,"),
                 km=round(s["dist"], 2), Preis=price_of(s, fuel), offen=s.get("isOpen", True),
                 Info=None, Leistung=None, lat=s["lat"], lon=s["lng"]) for s in stations]

df = pd.DataFrame(rows, columns=COLS)
if not is_ev and not df.empty:
    df = df.dropna(subset=["Preis"])
    if only_open:
        df = df[df.offen]
by_distance = is_ev or sort_by == "Entfernung"
df = df.sort_values("km" if by_distance else "Preis").reset_index(drop=True)
df["Label"] = df["Tankstelle"].astype(str) + " – " + df["Adresse"].astype(str)
sig = f"{fuel}_{round(lat, 3)}_{round(lng, 3)}_{radius}"  # ändert sich bei neuer Suche -> Auswahl wird zurückgesetzt

st.title(f"{'Ladesäulen' if is_ev else 'Günstigste Tankstellen'} im Umkreis von {eff_radius} km – {fuel_label}")
if is_ev and radius > EV_MAX_RADIUS_KM:
    st.caption(f"ℹ️ Für Ladesäulen ist der Umkreis auf {EV_MAX_RADIUS_KM} km begrenzt.")
if fuel == "superplus":
    st.caption("ℹ️ Tankerkönig liefert keine Super-Plus-Preise. Angezeigt wird eine Schätzung: "
               f"Super E5 + {SUPERPLUS_AUFSCHLAG:.2f} €.")
if df.empty:
    st.info("Keine passenden Ergebnisse gefunden. Tipp: Umkreis vergrößern oder „Nur geöffnete“ ausschalten.")
    st.stop()

if is_ev:
    nearest = df.loc[df.km.idxmin()]
    c1, c2, c3 = st.columns(3)
    c1.metric("Nächste Ladesäule", nearest.Tankstelle)
    c2.metric("Entfernung", f"{nearest.km} km")
    c3.metric("Ladesäulen gefunden", len(df))
else:
    best = df.loc[df.Preis.idxmin()]
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Günstigster Preis", f"{best.Preis:.3f} €")
    c2.metric("Tankstelle", best.Tankstelle)
    c3.metric("Entfernung", f"{best.km} km")
    c4.metric("Ø Preis im Umkreis", f"{df.Preis.mean():.3f} €")

tab1, tab2, tab3, tab4 = st.tabs(["Liste & Karte", "Favoriten", "Preisverlauf", "Lohnt sich der Umweg?"])

# ---------- Liste & Karte ----------
with tab1:
    left, right = st.columns([3, 2])
    cols = ["Tankstelle", "Adresse", "km"] + (["Info", "Leistung"] if is_ev else ["Preis", "offen"])
    with left:
        st.caption("👆 Zeile anklicken – die Karte zoomt zur Auswahl. Im Marker-Popup startet "
                   "„Navigation starten“ die Route.")
        event = st.dataframe(
            df[cols], hide_index=True, on_select="rerun", selection_mode="single-row",
            key=f"table_{sig}", **STRETCH,
            column_config={"Preis": st.column_config.NumberColumn(format="%.3f €"),
                           "km": st.column_config.NumberColumn("Entfernung (km)")})
    rows_sel = event.selection.rows if event and event.selection else []
    sel = rows_sel[0] if rows_sel and rows_sel[0] < len(df) else None
    with right:
        leaflet_map(df.to_dict("records"), sel, (lat, lng))
        if sel is not None:
            r = df.iloc[sel]
            st.link_button(f"🧭 Navigation zu {r.Tankstelle} starten", nav_url(r.lat, r.lon),
                           type="primary", **STRETCH)

# ---------- Favoriten (werden über die Station-ID gespeichert, bleiben bei Ortswechsel erhalten) ----------
with tab2:
    saved = load_favs()
    here = set(df.id)
    labels = dict(zip(df.id, df.Label))
    favs = st.multiselect("Favoriten wählen", df.id.tolist(), [f for f in saved if f in here],
                          format_func=lambda i: labels.get(i, i), key=f"favs_{sig}")
    merged = sorted(set(favs) | {f for f in saved if f not in here})
    if merged != sorted(saved):
        save_favs(merged)
    show = ["Tankstelle", "Adresse", "km"] + ([] if is_ev else ["Preis"])
    st.dataframe(df[df.id.isin(favs)][show], hide_index=True, **STRETCH,
                 column_config={"Preis": st.column_config.NumberColumn(format="%.3f €")})

# ---------- Preisverlauf ----------
with tab3:
    if is_ev:
        st.info("Für Ladesäulen gibt es keinen Preisverlauf (keine Preisdaten verfügbar).")
    else:
        idx = st.selectbox("Tankstelle", df.index, format_func=lambda i: df.at[i, "Label"], key=f"hist_{sig}")
        sid = df.at[idx, "id"]
        hist_col = "e5" if fuel == "superplus" else fuel
        try:
            h = pd.read_csv(HIST, parse_dates=["ts"]) if os.path.exists(HIST) else None
        except Exception:
            h = None
        if h is None:
            st.info("Noch kein Preisverlauf gespeichert (nur bei echten API-Abrufen).")
        else:
            h = h[h["id"] == sid].set_index("ts")[[hist_col]].dropna()
            if len(h) > 1:
                st.line_chart(h, y=hist_col)
            else:
                st.info("Noch zu wenige Messpunkte – die App speichert bei jedem Abruf (alle 5 Min.) einen Preis.")

# ---------- Lohnt sich der Umweg? ----------
with tab4:
    if is_ev:
        st.info("Die Umweg-Berechnung ist nur für Kraftstoffe verfügbar (Ladesäulen haben hier keine Preisdaten).")
    else:
        idx = st.selectbox("Tankstelle für den Umweg", df.index, format_func=lambda i: df.at[i, "Label"],
                           key=f"detour_{sig}")
        liters = st.number_input("Tankmenge (Liter)", 5.0, 120.0, 40.0)
        cons = st.number_input("Verbrauch (l/100 km)", 2.0, 20.0, 7.0)
        t = df.loc[idx]
        ref = df.loc[df.km.idxmin()]  # nächstgelegene Tankstelle als Vergleich
        umweg = t.km * 2 * 1.3  # Hin+Rück, Luftlinie -> Straße ca. +30 %
        ersparnis = (ref.Preis - t.Preis) * liters
        kosten = umweg * cons / 100 * t.Preis
        netto = ersparnis - kosten
        st.write(f"Vergleich: nächste Tankstelle *{ref.Tankstelle}* ({ref.Preis:.3f} €, {ref.km} km).")
        st.write(f"Ersparnis beim Tanken: {ersparnis:.2f} € · Umwegkosten (~{umweg:.1f} km): {kosten:.2f} €")
        (st.success if netto > 0 else st.error)(
            f"{'Lohnt sich' if netto > 0 else 'Lohnt sich nicht'}: {netto:+.2f} €")