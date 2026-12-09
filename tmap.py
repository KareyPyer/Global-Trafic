import asyncio
import json
import os
from datetime import datetime, timezone

import folium
import requests
import websockets
from skyfield.api import EarthSatellite, load, wgs84

# 1. Définir la région (Bounding Box : lat/lon min et max)
BBOX = {
    "lamin": 48.0,
    "lomin": -5.5,
    "lamax": 50.5,
    "lomax": -1.0,
}


def get_aircraft(bbox: dict) -> list[dict]:
    """Récupère les positions aériennes via OpenSky Network (REST)."""
    url = "https://opensky-network.org/api/states/all"
    try:
        resp = requests.get(url, params=bbox, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        print(f"[Avions] Erreur OpenSky : {exc}")
        return []

    flights = []
    for s in data.get("states") or []:
        lat, lon = s[6], s[5]
        if lat is not None and lon is not None:
            flights.append({
                "callsign": (s[1] or s[0] or "INCONNU").strip(),
                "country": s[2] or "",
                "lat": lat,
                "lon": lon,
                "alt_m": s[7] if s[7] is not None else s[13],
                "vel_ms": s[9],
            })
    return flights


def get_satellites_in_region(bbox: dict, limit_tle: int = 120) -> list[dict]:
    """Récupère des TLE CelesTrak et filtre les satellites au-dessus de la zone."""
    tle_url = "https://celestrak.org/NORAD/elements/gp.php?GROUP=active&FORMAT=tle"
    try:
        resp = requests.get(tle_url, timeout=20)
        resp.raise_for_status()
        lines = [line.strip() for line in resp.text.splitlines() if line.strip()]
    except Exception as exc:
        print(f"[Satellites] Erreur CelesTrak : {exc}")
        return []

    ts = load.timescale()
    now = ts.now()
    satellites = []

    # Les TLE sont groupés par blocs de 3 lignes : Nom, Ligne 1, Ligne 2
    for i in range(0, min(len(lines) - 2, limit_tle * 3), 3):
        name, l1, l2 = lines[i], lines[i + 1], lines[i + 2]
        if not (l1.startswith("1 ") and l2.startswith("2 ")):
            continue
        sat = EarthSatellite(l1, l2, name, ts)
        geocentric = sat.at(now)
        subpoint = wgs84.subpoint(geocentric)
        lat = subpoint.latitude.degrees
        lon = subpoint.longitude.degrees
        alt_km = subpoint.elevation.km

        if bbox["lamin"] <= lat <= bbox["lamax"] and bbox["lomin"] <= lon <= bbox["lomax"]:
            satellites.append({
                "name": name,
                "lat": lat,
                "lon": lon,
                "alt_km": round(alt_km, 1),
            })
    return satellites


async def get_ships_aisstream(bbox: dict, duration_sec: int = 8) -> list[dict]:
    """Écoute brièvement le WebSocket AISStream si AISSTREAM_API_KEY est définie."""
    api_key = os.getenv("AISSTREAM_API_KEY", "").strip()
    if not api_key:
        print("[Navires] Pas de clé AISSTREAM_API_KEY (nouvelles inscriptions closes / arrêt prévu fin déc. 2026).")
        return []

    ships_by_mmsi = {}
    # AISStream attend [[lat_min, lon_min], [lat_max, lon_max]]
    sub_msg = {
        "APIKey": api_key,
        "BoundingBoxes": [[[bbox["lamin"], bbox["lomin"]], [bbox["lamax"], bbox["lomax"]]]],
        "FilterMessageTypes": ["PositionReport"],
    }

    try:
        async with websockets.connect("wss://stream.aisstream.io/v0/stream") as ws:
            await ws.send(json.dumps(sub_msg))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + duration_sec
            while loop.time() < deadline:
                remaining = deadline - loop.time()
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                msg = json.loads(raw)
                meta = msg.get("MetaData", {})
                mmsi = meta.get("MMSI")
                lat = meta.get("latitude")
                lon = meta.get("longitude")
                if mmsi is not None and lat is not None and lon is not None:
                    ships_by_mmsi[mmsi] = {
                        "mmsi": mmsi,
                        "name": (meta.get("ShipName") or f"MMSI {mmsi}").strip(),
                        "lat": lat,
                        "lon": lon,
                    }
    except asyncio.TimeoutError:
        pass
    except Exception as exc:
        print(f"[Navires] Erreur AISStream : {exc}")

    return list(ships_by_mmsi.values())


def build_map(bbox: dict, flights: list[dict], ships: list[dict], sats: list[dict], out_file: str = "carte_region.html"):
    center_lat = (bbox["lamin"] + bbox["lamax"]) / 2
    center_lon = (bbox["lomin"] + bbox["lomax"]) / 2
    m = folium.Map(location=[center_lat, center_lon], zoom_start=7, tiles="OpenStreetMap")

    # Cadre de la bounding box
    folium.Rectangle(
        bounds=[(bbox["lamin"], bbox["lomin"]), (bbox["lamax"], bbox["lomax"])],
        color="#334155",
        weight=2,
        fill=False,
        tooltip="Zone surveillée",
    ).add_to(m)

    layer_flights = folium.FeatureGroup(name=f"Avions ({len(flights)})").add_to(m)
    layer_ships = folium.FeatureGroup(name=f"Navires ({len(ships)})").add_to(m)
    layer_sats = folium.FeatureGroup(name=f"Satellites ({len(sats)})").add_to(m)

    for f in flights:
        folium.CircleMarker(
            location=[f["lat"], f["lon"]],
            radius=5,
            color="#2563eb",
            fill=True,
            fill_opacity=0.85,
            popup=f"<b>Avion :</b> {f['callsign']}<br>Pays : {f['country']}<br>Alt : {f['alt_m']} m",
        ).add_to(layer_flights)

    for s in ships:
        folium.CircleMarker(
            location=[s["lat"], s["lon"]],
            radius=5,
            color="#0d9488",
            fill=True,
            fill_opacity=0.85,
            popup=f"<b>Navire :</b> {s['name']}<br>MMSI : {s['mmsi']}",
        ).add_to(layer_ships)

    for sat in sats:
        folium.CircleMarker(
            location=[sat["lat"], sat["lon"]],
            radius=6,
            color="#9333ea",
            fill=True,
            fill_opacity=0.85,
            popup=f"<b>Satellite :</b> {sat['name']}<br>Alt : {sat['alt_km']} km",
        ).add_to(layer_sats)

    folium.LayerControl(collapsed=False).add_to(m)
    m.save(out_file)
    print(f"Carte générée : {out_file} ({datetime.now(timezone.utc).isoformat()})")


if __name__ == "__main__":
    flights = get_aircraft(BBOX)
    sats = get_satellites_in_region(BBOX, limit_tle=150)
    ships = asyncio.run(get_ships_aisstream(BBOX, duration_sec=8))
    build_map(BBOX, flights, ships, sats)
