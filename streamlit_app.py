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
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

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
FAVS = "favorites.json"
BNETZA_CACHE, BNETZA_PARQUET = "bnetza_ev_cache.csv", "bnetza_ev_cache.parquet"
BNETZA_PAGES = [
    "https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/E-Mobilitaet/Ladesaeulenkarte/start.html",
    "https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/E-Mobilitaet/start.html",
]
BNETZA_TTL_SEC = 86400  # lokale BNetzA-Datei nach 24 Stunden automatisch aktualisieren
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
    return d.get("stations", [])


def _overpass_bbox(lat, lng, rad_km):
    """Schnelle Bounding-Box (Süd, West, Nord, Ost) für Overpass statt langsamer around-Suche."""
    dlat = rad_km / 111.32
    dlng = rad_km / (111.32 * max(math.cos(math.radians(lat)), 0.1))
    return lat - dlat, lng - dlng, lat + dlat, lng + dlng


def _query_overpass(url, query):
    r = requests.post(url, data={"data": query}, headers=UA, timeout=5)
    r.raise_for_status()
    return r.json()


def _query_photon_ev(term, lat, lng, bbox_str):
    r = requests.get(
        "https://photon.komoot.io/api/",
        params={
            "q": term,
            "lat": lat,
            "lon": lng,
            "bbox": bbox_str,
            "osm_tag": "amenity:charging_station",
            "limit": 50,
        },
        headers=UA,
        timeout=6,
    )
    r.raise_for_status()
    return r.json().get("features", [])


def _fetch_ev_photon(lat, lng):
    """Schneller Fallback über OpenStreetMap Photon (~0,2 s), falls Overpass überlastet ist."""
    s, w, n, e = _overpass_bbox(lat, lng, EV_MAX_RADIUS_KM)
    bbox_str = f"{w:.4f},{s:.4f},{e:.4f},{n:.4f}"
    terms = ["Ladesäule", "Ladestation", "Charging", "EnBW", "IONITY", "Tesla"]
    seen = {}
    with ThreadPoolExecutor(max_workers=len(terms)) as pool:
        futures = [pool.submit(_query_photon_ev, t, lat, lng, bbox_str) for t in terms]
        for fut in as_completed(futures, timeout=7):
            try:
                for f in fut.result():
                    props = f.get("properties", {})
                    coords = f.get("geometry", {}).get("coordinates", [])
                    if len(coords) < 2:
                        continue
                    oid = props.get("osm_id") or f"{coords[1]:.5f}_{coords[0]:.5f}"
                    if oid in seen:
                        continue
                    street = " ".join(
                        str(x) for x in [props.get("street"), props.get("housenumber")] if x
                    )
                    city = props.get("city") or props.get("locality") or ""
                    addr = ", ".join(x for x in [street, city] if x) or "Adresse unbekannt"
                    seen[oid] = dict(
                        id=f"ev_{oid}",
                        Tankstelle=props.get("name") or "Ladesäule",
                        Marke="",
                        Adresse=addr,
                        Info="–",
                        Leistung="–",
                        lat=float(coords[1]),
                        lon=float(coords[0]),
                    )
            except Exception:
                continue
    return list(seen.values())


def demo_ev_data(lat, lng):
    """Notfall-Demo-Ladesäulen, falls alle OpenStreetMap-Dienste gleichzeitig ausfallen."""
    random.seed(11)
    samples = [
        ("Demo Stadtwerke Ladesäule", "Typ 2", "22 kW"),
        ("Demo EnBW Schnelllader", "CCS, Typ 2", "150 kW"),
        ("Demo IONITY Ladepark", "CCS", "350 kW"),
        ("Demo Aral pulse", "CCS, CHAdeMO", "300 kW"),
        ("Demo Parkhaus Ladepunkt", "Typ 2", "11 kW"),
    ]
    out = []
    for i, (name, info, power) in enumerate(samples):
        la, lo = lat + random.uniform(-0.025, 0.025), lng + random.uniform(-0.035, 0.035)
        out.append(dict(
            id=f"ev_demo_{i}", Tankstelle=name, Marke=name.split()[1],
            Adresse=f"Ladestraße {i + 1}", Info=info, Leistung=power, lat=la, lon=lo))
    return out


@st.cache_data(ttl=1800, show_spinner="Ladesäulen werden geladen …")
def _fetch_ev_area(lat_r, lng_r):
    """Lädt einmalig Ladesäulen im 10-km-Bereich: erst Overpass (parallel, 5 s), dann Photon-Fallback."""
    s, w, n, e = _overpass_bbox(lat_r, lng_r, EV_MAX_RADIUS_KM)
    q = f'[out:json][timeout:5];node["amenity"="charging_station"]({s:.4f},{w:.4f},{n:.4f},{e:.4f});out;'
    data = None
    pool = ThreadPoolExecutor(max_workers=len(OVERPASS_URLS))
    futures = [pool.submit(_query_overpass, url, q) for url in OVERPASS_URLS]
    try:
        for fut in as_completed(futures, timeout=6):
            try:
                data = fut.result()
                break
            except Exception:
                continue
    except Exception:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if data is not None:
        items = []
        for elem in data.get("elements", []):
            t = elem.get("tags", {})
            sockets = [k.split(":", 2)[1].replace("_", " ").title() for k in t
                       if k.startswith("socket:") and k.count(":") == 1]
            if t.get("charging_station:output"):
                power = t["charging_station:output"]
            elif t.get("capacity"):
                power = f'{t["capacity"]} Ladepunkte'
            else:
                power = "–"
            items.append(dict(
                id=f'ev{elem["id"]}',
                Tankstelle=t.get("name") or t.get("operator") or "Ladesäule",
                Marke=t.get("operator") or t.get("network") or "",
                Adresse=" ".join(x for x in [t.get("addr:street", ""), t.get("addr:housenumber", "")] if x)
                        or "Adresse unbekannt",
                Info=", ".join(sockets) or "–",
                Leistung=power,
                lat=elem["lat"],
                lon=elem["lon"],
            ))
        return items, "overpass"

    photon_items = _fetch_ev_photon(lat_r, lng_r)
    if photon_items:
        return photon_items, "photon"

    return demo_ev_data(lat_r, lng_r), "demo"


def _find_bnetza_csv_url():
    """Sucht auf der offiziellen BNetzA-Seite den aktuellen Direktlink zur Ladesäulenregister-CSV."""
    for page_url in BNETZA_PAGES:
        try:
            r = requests.get(page_url, headers=UA, timeout=10)
            r.raise_for_status()
            links = re.findall(r'href=["\']([^"\']*Ladesaeulenregister[^"\']*\.csv[^"\']*)["\']', r.text, re.I)
            if links:
                u = links[0]
                return u if u.startswith("http") else f"https://www.bundesnetzagentur.de{u}"
        except Exception:
            continue
    return None


def _ensure_bnetza_file():
    """Lädt die BNetzA-CSV einmalig herunter und aktualisiert sie automatisch nach 24 Stunden."""
    if os.path.exists(BNETZA_CACHE):
        age = time.time() - os.path.getmtime(BNETZA_CACHE)
        if age < BNETZA_TTL_SEC and os.path.getsize(BNETZA_CACHE) > 50_000:
            return BNETZA_CACHE
    url = _find_bnetza_csv_url()
    if not url:
        return BNETZA_CACHE if os.path.exists(BNETZA_CACHE) else None
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    tmp = f"{BNETZA_CACHE}.tmp"
    with open(tmp, "wb") as f:
        f.write(r.content)
    os.replace(tmp, BNETZA_CACHE)
    return BNETZA_CACHE


def _pick_col(cols, *keywords):
    for kw in keywords:
        for c in cols:
            if kw in c.lower():
                return c
    return None


@st.cache_data(ttl=BNETZA_TTL_SEC, show_spinner="Bundesnetzagentur-Ladesäulenregister wird geladen …")
def _load_bnetza_df():
    """Parst das offizielle BNetzA-Ladesäulenregister in ein schlankes, blitzschnell filterbares DataFrame."""
    path = _ensure_bnetza_file()
    if not path:
        return None

    # Schneller Parquet-Cache (~0,1 s Ladezeit), solange neuer als die CSV-Datei
    if os.path.exists(BNETZA_PARQUET) and os.path.getmtime(BNETZA_PARQUET) >= os.path.getmtime(path):
        try:
            return pd.read_parquet(BNETZA_PARQUET)
        except Exception:
            pass

    header_idx = 0
    with open(path, encoding="cp1252", errors="replace") as f:
        for i in range(40):
            line = f.readline()
            if not line:
                break
            low = line.lower()
            if "betreiber" in low and "breitengrad" in low:
                header_idx = i
                break

    raw = pd.read_csv(path, sep=";", skiprows=header_idx, encoding="cp1252", dtype=str, low_memory=False)
    raw.columns = [str(c).strip() for c in raw.columns]
    cols = list(raw.columns)

    c_lat = _pick_col(cols, "breitengrad")
    c_lon = _pick_col(cols, "längengrad", "laengengrad", "langengrad")
    if not c_lat or not c_lon:
        return None

    lat_s = pd.to_numeric(raw[c_lat].fillna("").str.replace(",", ".", regex=False).str.strip(), errors="coerce")
    lon_s = pd.to_numeric(raw[c_lon].fillna("").str.replace(",", ".", regex=False).str.strip(), errors="coerce")

    c_name = _pick_col(cols, "anzeigename", "betreiber")
    c_op = _pick_col(cols, "betreiber")
    c_str = _pick_col(cols, "straße", "strasse")
    c_hnr = _pick_col(cols, "hausnummer")
    c_plz = _pick_col(cols, "postleitzahl", "plz")
    c_ort = _pick_col(cols, "ort")
    c_kw = _pick_col(cols, "nennleistung ladeeinrichtung", "anschlussleistung", "nennleistung")
    c_cnt = _pick_col(cols, "anzahl ladepunkte")
    c_id = _pick_col(cols, "ladeeinrichtungs-id", "ladeinrichtungs-id")
    c_plug1 = _pick_col(cols, "steckertypen1", "steckertyp")
    c_art = _pick_col(cols, "art der ladeeinrichtung")

    def _s(col):
        return raw[col].fillna("").astype(str).str.strip() if col else pd.Series("", index=raw.index)

    name = _s(c_name)
    op = _s(c_op)
    name = name.where(name != "", op).where(lambda s: s != "", "Ladesäule")

    street = (_s(c_str) + " " + _s(c_hnr)).str.strip()
    city = (_s(c_plz) + " " + _s(c_ort)).str.strip()
    addr = street.where(city == "", (street + ", " + city).str.strip(" ,"))
    addr = addr.where(addr != "", "Adresse unbekannt")

    if c_kw:
        kw_clean = _s(c_kw).str.replace(",", ".", regex=False)
        power = kw_clean.where(kw_clean == "", kw_clean + " kW")
    else:
        power = pd.Series("", index=raw.index)
    if c_cnt:
        cnt = _s(c_cnt)
        power = power.where(cnt == "", (power + " (" + cnt + " LP)").str.strip())
    power = power.where(power != "", "–")

    info = _s(c_plug1)
    if c_art:
        art = _s(c_art)
        info = info.where(info != "", art)
    info = info.where(info != "", "–")

    ids = ("bnetza_" + _s(c_id)) if c_id else pd.Series([f"bnetza_{i}" for i in range(len(raw))], index=raw.index)

    out = pd.DataFrame(dict(
        id=ids, Tankstelle=name, Marke=op, Adresse=addr,
        Info=info, Leistung=power, lat=lat_s, lon=lon_s,
    ))
    out = out.dropna(subset=["lat", "lon"]).reset_index(drop=True)
    try:
        out.to_parquet(BNETZA_PARQUET, index=False)
    except Exception:
        pass
    return out


def _fetch_ev_bnetza(lat, lng, rad):
    df_all = _load_bnetza_df()
    if df_all is None or df_all.empty:
        return []
    s, w, n, e = _overpass_bbox(lat, lng, rad)
    sub = df_all[(df_all.lat >= s) & (df_all.lat <= n) & (df_all.lon >= w) & (df_all.lon <= e)]
    if sub.empty:
        return []
    out = []
    for r in sub.itertuples(index=False):
        km = dist_km(lat, lng, r.lat, r.lon)
        if km <= rad:
            out.append(dict(
                id=r.id, Tankstelle=r.Tankstelle, Marke=r.Marke, Adresse=r.Adresse,
                km=round(km, 2), Preis=None, offen=True, Info=r.Info, Leistung=r.Leistung,
                lat=r.lat, lon=r.lon,
            ))
    return out


def fetch_ev(lat, lng, rad):
    """Ladesäulen: primär BNetzA-Register (vollständig & blitzschnell), sonst Overpass -> Photon -> Demo."""
    try:
        bnetza_rows = _fetch_ev_bnetza(lat, lng, rad)
        if bnetza_rows:
            return bnetza_rows, "bnetza"
    except Exception:
        pass

    items, source = _fetch_ev_area(round(lat, 3), round(lng, 3))
    out = []
    for item in items:
        km = dist_km(lat, lng, item["lat"], item["lon"])
        if km > rad:
            continue
        row = dict(item)
        row["km"] = round(km, 2)
        row["Preis"] = None
        row["offen"] = True
        out.append(row)
    return out, source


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
        fav_badge = " ⭐" if r.get("⭐") else ""
        popup = (f'<b>{html.escape(str(r["Tankstelle"]))}{fav_badge}</b><br>{html.escape(str(r["Adresse"]))}{preis}{extra}'
                 f'<br><a href="{nav_url(r["lat"], r["lon"])}" target="_blank" rel="noopener" '
                 f'style="display:inline-block;margin-top:6px;padding:6px 10px;background:#1a73e8;color:#fff;'
                 f'border-radius:6px;text-decoration:none;font-weight:600">🧭 Navigation starten</a>')
        pts.append(dict(lat=r["lat"], lon=r["lon"], popup=popup, sel=(i == selected), fav=bool(r.get("⭐"))))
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
  const m = p.fav
    ? L.circleMarker([p.lat, p.lon], {{radius: 9, color: '#b45309', fillColor: '#facc15', fillOpacity: 0.95, weight: 2}}).addTo(map).bindPopup(p.popup)
    : L.marker([p.lat, p.lon]).addTo(map).bindPopup(p.popup);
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
st.sidebar.caption("Daten: Tankerkönig.de, Bundesnetzagentur (CC BY 4.0), © OpenStreetMap-Mitwirkende")

# ---------------------------------------------------------------------------
# Daten laden
# ---------------------------------------------------------------------------
eff_radius = radius
ev_source = None
if is_ev:
    try:
        rows, ev_source = fetch_ev(lat, lng, eff_radius)
        if ev_source == "photon":
            st.info("ℹ️ Die OpenStreetMap-Overpass-Server sind gerade überlastet – Ladesäulen werden über den schnelleren OSM-Photon-Dienst angezeigt (ohne Leistungsangaben).")
        elif ev_source == "demo":
            st.warning("Die Ladesäulen-Server sind gerade nicht erreichbar – es werden Demo-Ladesäulen angezeigt.")
    except Exception as e:
        st.error(f"Ladesäulen konnten nicht geladen werden: {e}")
        rows = []
else:
    api_key = get_key()
    if not api_key:
        st.info("Kein Tankerkönig API-Key eingetragen – es werden Demo-Daten angezeigt.")
        stations = demo_data(lat, lng)
    else:
        try:
            stations = fetch(lat, lng, api_key, radius)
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
if is_ev and ev_source == "bnetza":
    st.caption("ℹ️ Quelle: Offizielles Ladesäulenregister der Bundesnetzagentur (lokal zwischengespeichert, automatische Aktualisierung alle 24 Std.).")
elif is_ev and radius > EV_MAX_RADIUS_KM:
    st.caption(f"ℹ️ Für OpenStreetMap-Ladesäulen ist der Umkreis auf {EV_MAX_RADIUS_KM} km begrenzt.")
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

if "favs" not in st.session_state:
    st.session_state["favs"] = load_favs()


def toggle_fav(sid):
    favs = list(st.session_state["favs"])
    if sid in favs:
        favs.remove(sid)
    else:
        favs.append(sid)
    st.session_state["favs"] = sorted(set(favs))
    save_favs(st.session_state["favs"])


saved_set = set(st.session_state["favs"])
df["⭐"] = df["id"].isin(saved_set)
fav_count_here = int(df["⭐"].sum())
fav_tab_label = f"⭐ Favoriten ({fav_count_here})" if fav_count_here else "⭐ Favoriten"

tab1, tab2, tab3, tab4 = st.tabs(["Liste & Karte", fav_tab_label, "Preisvergleich & Statistik", "Lohnt sich der Umweg?"])

# ---------- Liste & Karte ----------
with tab1:
    left, right = st.columns([3, 2])
    cols = ["⭐", "Tankstelle", "Adresse", "km"] + (["Info", "Leistung"] if is_ev else ["Preis", "offen"])
    with left:
        st.caption("☑️ Häkchen in der ⭐-Spalte setzen, um Stationen direkt zu favorisieren.")
        edited = st.data_editor(
            df[cols],
            hide_index=True,
            disabled=[c for c in cols if c != "⭐"],
            key=f"editor_{sig}",
            **STRETCH,
            column_config={
                "⭐": st.column_config.CheckboxColumn("⭐", help="Anklicken zum Favorisieren", width="small"),
                "Preis": st.column_config.NumberColumn(format="%.3f €"),
                "km": st.column_config.NumberColumn("Entfernung (km)"),
            },
        )
        new_here_favs = set(df.loc[edited["⭐"].fillna(False).to_numpy(), "id"])
        old_here_favs = saved_set & set(df["id"])
        if new_here_favs != old_here_favs:
            st.session_state["favs"] = sorted((saved_set - set(df["id"])) | new_here_favs)
            save_favs(st.session_state["favs"])
            st.rerun()

    with right:
        sel_options = [None] + df.index.tolist()
        sel = st.selectbox(
            "Station auf der Karte fokussieren",
            sel_options,
            format_func=lambda i: "Alle anzeigen …" if i is None else f"{'⭐ ' if df.at[i, '⭐'] else ''}{df.at[i, 'Label']} ({df.at[i, 'km']} km)",
            key=f"map_sel_{sig}",
        )
        leaflet_map(df.to_dict("records"), sel, (lat, lng))
        if sel is not None:
            r = df.iloc[sel]
            is_fav = r.id in saved_set
            b1, b2 = st.columns(2)
            with b1:
                if st.button(
                    "⭐ Aus Favoriten entfernen" if is_fav else "☆ Als Favorit speichern",
                    key=f"star_{sig}_{r.id}",
                    type="secondary" if is_fav else "primary",
                    **STRETCH,
                ):
                    toggle_fav(r.id)
                    st.rerun()
            with b2:
                st.link_button("🧭 Navigation starten", nav_url(r.lat, r.lon),
                               type="primary", **STRETCH)

# ---------- Favoriten (werden über die Station-ID gespeichert, bleiben bei Ortswechsel erhalten) ----------
with tab2:
    fav_df = df[df["⭐"]].reset_index(drop=True)
    if fav_df.empty:
        st.info("Noch keine Favoriten in diesem Umkreis. Setze im Reiter „Liste & Karte“ einfach ein Häkchen in der **⭐-Spalte**.")
    else:
        show = ["⭐", "Tankstelle", "Adresse", "km"] + (["Info", "Leistung"] if is_ev else ["Preis", "offen"])
        f_left, f_right = st.columns([3, 2])
        with f_left:
            st.caption("☑️ Häkchen entfernen, um eine Station wieder aus den Favoriten zu löschen.")
            fav_edited = st.data_editor(
                fav_df[show],
                hide_index=True,
                disabled=[c for c in show if c != "⭐"],
                key=f"fav_editor_{sig}",
                **STRETCH,
                column_config={
                    "⭐": st.column_config.CheckboxColumn("⭐", help="Häkchen entfernen zum Löschen", width="small"),
                    "Preis": st.column_config.NumberColumn(format="%.3f €"),
                    "km": st.column_config.NumberColumn("Entfernung (km)"),
                },
            )
            kept_favs = set(fav_df.loc[fav_edited["⭐"].fillna(False).to_numpy(), "id"])
            removed_favs = set(fav_df["id"]) - kept_favs
            if removed_favs:
                st.session_state["favs"] = sorted(saved_set - removed_favs)
                save_favs(st.session_state["favs"])
                st.rerun()
        with f_right:
            fav_sel_options = [None] + fav_df.index.tolist()
            fav_sel = st.selectbox(
                "Favorit auf der Karte fokussieren",
                fav_sel_options,
                format_func=lambda i: "Alle Favoriten anzeigen …" if i is None else f"⭐ {fav_df.at[i, 'Label']} ({fav_df.at[i, 'km']} km)",
                key=f"fav_map_sel_{sig}",
            )
            leaflet_map(fav_df.to_dict("records"), fav_sel, (lat, lng))
            if fav_sel is not None:
                fr = fav_df.iloc[fav_sel]
                st.link_button(f"🧭 Navigation zu {fr.Tankstelle} starten", nav_url(fr.lat, fr.lon),
                               type="primary", **STRETCH)

# ---------- Preisvergleich & Statistik ----------
with tab3:
    st.subheader("🔍 Direkter Vergleich ab deinem genauen Standort")
    addr_col, lit_col, cons_col = st.columns([2.4, 1, 1])
    with addr_col:
        exact_addr = st.text_input(
            "Genauer Startstandort (optional, z. B. Straße & Hausnummer)",
            value="",
            placeholder=f"Aktuell: {place_name} – hier genaue Adresse eingeben …",
            key=f"cmp_addr_{sig}",
        )
    with lit_col:
        cmp_liters = st.number_input("Tankmenge (Liter)", 5.0, 120.0, 50.0, key=f"cmp_lit_{sig}", disabled=is_ev)
    with cons_col:
        cmp_cons = st.number_input("Verbrauch (l/100 km)", 2.0, 20.0, 7.0, key=f"cmp_cons_{sig}", disabled=is_ev)

    cmp_lat, cmp_lng, cmp_label = lat, lng, place_name
    if exact_addr.strip():
        try:
            g_cmp = geocode(exact_addr.strip())
            if g_cmp:
                cmp_lat, cmp_lng, cmp_label = g_cmp
            else:
                st.warning("Adresse nicht gefunden – es wird dein aktueller Suchort verwendet.")
        except Exception as e:
            st.warning(f"Adresssuche fehlgeschlagen ({e}) – es wird dein aktueller Suchort verwendet.")
    st.caption(f"📍 Berechnung ab: **{cmp_label}**")

    default_sel = df.index[: min(3, len(df))].tolist()
    picked = st.multiselect(
        f"Wähle 2 bis 3 {'Ladesäulen' if is_ev else 'Tankstellen'} zum Vergleichen",
        df.index.tolist(),
        default=default_sel,
        max_selections=3,
        format_func=lambda i: f"{df.at[i, 'Label']} ({df.at[i, 'km']} km"
                              + (f", {df.at[i, 'Preis']:.3f} €)" if not is_ev else ")"),
        key=f"cmp_pick_{sig}",
    )

    if not picked:
        st.info("Bitte wähle oben mindestens eine Station aus der Liste aus.")
    else:
        cmp_df = df.loc[picked].copy().reset_index(drop=True)
        cmp_df["km_start"] = [round(dist_km(cmp_lat, cmp_lng, r.lat, r.lon), 2) for r in cmp_df.itertuples()]
        cmp_df["fahrstrecke_km"] = (cmp_df["km_start"] * 1.3).round(1)

        card_cols = st.columns(len(cmp_df))
        if is_ev:
            min_km = cmp_df["km_start"].min()
            for col, r in zip(card_cols, cmp_df.itertuples()):
                with col:
                    with st.container(border=True):
                        st.markdown(f"**{r.Tankstelle}**")
                        st.caption(r.Adresse)
                        is_nearest = r.km_start <= min_km + 1e-6
                        delta_km = "Am nächsten" if is_nearest else f"+{r.km_start - min_km:.2f} km"
                        st.metric("Entfernung (Luftlinie)", f"{r.km_start:.2f} km", delta=delta_km,
                                  delta_color="normal" if is_nearest else "inverse")
                        st.write(f"🚗 ca. **{r.fahrstrecke_km:.1f} km** Fahrstrecke")
                        st.write(f"⚡ Leistung: **{r.Leistung}**")
                        st.write(f"🔌 Anschlüsse: {r.Info}")
                        st.link_button("🧭 Navigation starten", nav_url(r.lat, r.lon), **STRETCH)

            st.markdown("#### Entfernungsvergleich (km)")
            st.bar_chart(cmp_df.set_index("Tankstelle")[["km_start"]].rename(columns={"km_start": "Entfernung (km)"}))
        else:
            cmp_df["fill_cost"] = cmp_df["Preis"] * cmp_liters
            # Hin- und Rückfahrt (fahrstrecke_km * 2) als Spritkosten
            cmp_df["drive_cost"] = (cmp_df["fahrstrecke_km"] * 2) * (cmp_cons / 100.0) * cmp_df["Preis"]
            cmp_df["total_cost"] = cmp_df["fill_cost"] + cmp_df["drive_cost"]

            best_eff = cmp_df.loc[cmp_df["total_cost"].idxmin()]
            worst_eff = cmp_df.loc[cmp_df["total_cost"].idxmax()]
            if len(cmp_df) > 1:
                net_save = worst_eff["total_cost"] - best_eff["total_cost"]
                st.success(
                    f"🏆 **Beste Wahl inkl. Anfahrt & Verbrauch ({cmp_cons:.1f} l/100 km):** "
                    f"**{best_eff['Tankstelle']}** ({best_eff['total_cost']:.2f} € gesamt – "
                    f"spart effektiv **{net_save:.2f} €** gegenüber {worst_eff['Tankstelle']})."
                )

            min_total = cmp_df["total_cost"].min()
            for col, r in zip(card_cols, cmp_df.itertuples()):
                with col:
                    with st.container(border=True):
                        st.markdown(f"**{r.Tankstelle}**")
                        st.caption(r.Adresse)
                        diff_tot = r.total_cost - min_total
                        is_best = diff_tot <= 0.005
                        delta_txt = "Effektiv günstigste" if is_best else f"+{diff_tot:.2f} € gesamt"
                        st.metric("Effektiv gesamt (inkl. Fahrt)", f"{r.total_cost:.2f} €", delta=delta_txt,
                                  delta_color="normal" if is_best else "inverse")
                        st.write(f"🏷️ Literpreis: **{r.Preis:.3f} €/L** · Tankfüllung ({cmp_liters:.0f} L): **{r.fill_cost:.2f} €**")
                        st.write(f"🚗 Hin & Rück (~{r.fahrstrecke_km * 2:.1f} km): **{r.drive_cost:.2f} €** Anfahrtskosten")
                        st.write(f"📏 Entfernung: **{r.km_start:.2f} km** Luftlinie · {'🟢 Geöffnet' if r.offen else '🔴 Geschlossen'}")
                        st.link_button("🧭 Navigation starten", nav_url(r.lat, r.lon), **STRETCH)

            st.markdown("#### Effektive Gesamtkosten im Vergleich (€ für Tankfüllung + Hin-/Rückfahrt)")
            st.bar_chart(
                cmp_df.set_index("Tankstelle")[["fill_cost", "drive_cost"]].rename(
                    columns={"fill_cost": "Tankfüllung (€)", "drive_cost": "Anfahrtskosten (€)"}
                )
            )

    st.divider()
    st.subheader(f"📊 Umkreis-Statistik ({eff_radius} km)")
    if is_ev:
        kw_vals = pd.to_numeric(df["Leistung"].str.extract(r"(\d+(?:\.\d+)?)")[0], errors="coerce")
        fast_cnt = int((kw_vals >= 50).sum())
        normal_cnt = int((kw_vals < 50).sum())
        s1, s2, s3 = st.columns(3)
        s1.metric("Ladesäulen gesamt", len(df))
        s2.metric("Schnelllader (≥ 50 kW)", fast_cnt)
        s3.metric("Normallader (< 50 kW)", normal_cnt)
    else:
        p_min, p_avg, p_max = df["Preis"].min(), df["Preis"].mean(), df["Preis"].max()
        s1, s2, s3, s4 = st.columns(4)
        s1.metric("Günstigster Preis", f"{p_min:.3f} €")
        s2.metric("Durchschnitt", f"{p_avg:.3f} €")
        s3.metric("Teuerster Preis", f"{p_max:.3f} €")
        s4.metric(f"Max. Ersparnis ({cmp_liters:.0f} L)", f"{(p_max - p_min) * cmp_liters:.2f} €")

        k1, k2, k3 = st.columns(3)
        k1.metric("Kosten / 100 km (günstigste)", f"{p_min * cmp_cons:.2f} €")
        k2.metric("Kosten / 100 km (Ø Umkreis)", f"{p_avg * cmp_cons:.2f} €",
                  delta=f"+{(p_avg - p_min) * cmp_cons:.2f} €", delta_color="inverse")
        k3.metric(f"Reichweite ({cmp_liters:.0f} L)", f"{(cmp_liters / cmp_cons) * 100:.0f} km")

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