#!/usr/bin/env python3
"""Front-modell adatgyűjtő: minden nyers adat archiválása a későbbi
saját modellhez és a modellek pontosságának méréséhez.

Mit gyűjt (minden futáskor csak az újat):
  obs-1h/   HungaroMet automata állomások óránkénti mérései (kb. 140 állomás,
            ebből kb. 73 légnyomással), napi fájlokban; a forrás csak az utolsó
            24 órát tartja meg.
  obs-10m/  ugyanezek tízpercenként (műszerszinti nyomás, hőmérséklet, szél):
            a front-átvonulás időzítésének mérésére.
  arome/    a HungaroMet AROME modell (2,5 km, 48 óra) összes felszíni
            változója a pontokra mintavételezve (rács + állomások). A forrás
            ciklusonként csak a legutóbbi futást tartja meg, archívum nincs.
  openmeteo/ az Open-Meteo előrejelzése ugyanazokra a pontokra. CSAK a GitHub
            Actionből (FRONT_OPENMETEO=1), mert helyben az otthoni gyűjtővel
            közös IP-cím keretét terhelné; tesztben tilos.
  frontcode.csv  a HungaroMet napi fronthatás-kódja (meteorológus minősítése),
            2023-tól.
  meta/     az állomás-metaadat fájlok, változáskor.
  points.json   a mintavételi pontok (0,5 fokos rács és az állomások).
  state.json    mit dolgoztunk már fel, és forrásonként az utolsó siker/hiba.

A kimeneti mappa a "front-data" ág munkapéldánya (ld. front-collect.yml).
Minden forrás külön próbálkozik; ha bármelyik hibázik, a többi eredménye
megmarad, és a futás 1-es kóddal ér véget (így az állapot-dashboardon látszik).

Forrás és feltétel: HungaroMet Nonprofit Zrt. Meteorológiai Adattár
(odp.met.hu), a forrás feltüntetésével; Open-Meteo.com (CC BY 4.0).

Használat:
  python3 tools/front_collect.py --data ../front-data
  python3 tools/front_collect.py --data DIR --arome-vars mslpres,T2 --arome-max-runs 1
  python3 tools/front_collect.py --data DIR --openmeteo-fixture minta.json
"""

import argparse
import csv
import datetime as dt
import lzma
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ODP = "https://odp.met.hu"
OBS_1H = f"{ODP}/weather/weather_reports/synoptic/hungary/hourly/csv/"
OBS_10M = f"{ODP}/weather/weather_reports/synoptic/hungary/10_minutes/csv/"
FRONT_RECENT = f"{ODP}/weather/weather_reports/frontcode/recent/front_code_akt.zip"
FRONT_HIST = f"{ODP}/weather/weather_reports/frontcode/historical/front_code_LATEST_hist.zip"
# A mai nap kódja: a napi fájl kb. délben jelenik meg, a recent zip csak
# tegnapig tart.
FRONT_TODAY = f"{ODP}/weather/weather_reports/frontcode/front_code_LATEST.csv"
META_FILES = [
    f"{ODP}/weather/weather_reports/synoptic/hungary/meta/station_meta_auto.csv",
    f"{ODP}/weather/weather_reports/synoptic/hungary/meta/station_meta_auto_wind.csv",
]
AROME = f"{ODP}/weather/nwp/AROME/nc/"
AROME_CYCLES = ["00", "06", "12", "18"]
AROME_LEADS = list(range(49))
AROME_STATIC = {"lsmask", "surfgeo"}
# Kerekítés a fizikailag értelmes pontosságra (a mérés sem pontosabb), mert a
# zajos utolsó tizedesek miatt a tömörített archívum kétszer akkora lenne.
def arome_decimals(var):
    """Tizedesjegyek: negatív = tízesekre stb. (Pa: -1 = 0,1 hPa)."""
    if var in ("mslpres", "PSurf", "CCL", "pblh") or var.startswith("Geopot"):
        return -1
    if var == "SWRadSurf":
        return -3
    if var.startswith("RelHum") or var == "Cape":
        return 0
    if var == "CloudTot":
        return 2
    return 1


def round_to(v, dec):
    return int(round(v, dec)) if dec <= 0 else round(v, dec)

OPENMETEO_URL = "https://api.open-meteo.com/v1/forecast"
OPENMETEO_HOURLY = [
    "pressure_msl", "surface_pressure", "temperature_2m", "dew_point_2m",
    "relative_humidity_2m", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m",
    "precipitation", "cloud_cover", "cape", "weather_code",
    "temperature_850hPa", "geopotential_height_850hPa",
]
OPENMETEO_CHUNK = 100
# Hosszú távú Open-Meteo (a front-kártya "előre, amennyire lehet" görbéjéhez):
# csak a front-jelző bemenetei, csak a nyomásmérő állomásokra, 16 napra. A 14
# napnál hosszabb kérés kétszeres kvótát számol: 74 pont x 2 = 148 egység
# futásonként, naponta kb. 600 (a keret 10 000).
OPENMETEO_LONG_HOURLY = [
    "pressure_msl", "temperature_2m", "relative_humidity_2m", "wind_speed_10m",
    "wind_direction_10m", "wind_gusts_10m", "precipitation",
]
OPENMETEO_LONG_DAYS = 16
GRID_LATS = [45.5 + 0.5 * i for i in range(7)]   # 45.5 ... 48.5
GRID_LONS = [16.0 + 0.5 * i for i in range(15)]  # 16.0 ... 23.0
SEEN_KEEP_DAYS = 3
# A tengerszinti nyomást (p0) is mérő állomások (2026-12-31); a front-jelző
# (front_model.py) ezekre tanult, és ezekre fut.
P0_STATIONS = (
    "13711 15310 16204 16414 17809 23201 23703 24423 24510 24709 25820 26505 "
    "26514 27815 28700 33720 34233 34234 34429 34500 35116 35122 35315 35418 "
    "36100 36301 36500 36709 37402 37613 38305 38528 38537 39115 42708 43613 "
    "43617 44121 44214 44505 44527 44811 46214 46304 46400 47606 47710 48101 "
    "51705 52313 52523 52614 52733 52744 53101 53215 53521 54309 55211 55405 "
    "55507 56312 57202 57311 58116 62612 63101 63306 63413 63502 64310 64711 "
    "66522 72618"
).split()
USER_AGENT = "holazeso-front-collector/1.0"


def log(msg):
    print(msg, flush=True)


def http_get(url, timeout=60, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return res.read()
        except Exception as err:  # hálózati hiba: rövid várakozás, újra
            last = err
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def listing(url, pattern):
    """Apache-könyvtárlista: a mintára illeszkedő fájlnevek, egyszer."""
    html = http_get(url).decode("utf-8", "replace")
    return sorted(set(re.findall(pattern, html)))


def unzip_single(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = [n for n in z.namelist() if not n.endswith("/")]
        return z.read(names[0])


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# xz-tömörítés (stdlib lzma): kb. harmadával kisebb, mint a gzip; azonos
# tartalom azonos bájtokat ad, így nincs fölösleges git-változás.
def write_json_xz(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path.write_bytes(lzma.compress(raw, preset=9))


def write_text_xz(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(lzma.compress(text.encode("utf-8"), preset=9))


def read_text_xz(path):
    return lzma.decompress(path.read_bytes()).decode("utf-8")


# ---------------------------------------------------------------- állomások

def parse_obs_csv(text):
    """A HABP_* csv: fejléc, majd sorok. Visszaad: (mezők, sorok, állomások).
    A Q_* (fenntartott minőségkód) oszlopokat és az EOR-t elhagyjuk; az
    állomásnév és a koordináta az állomás-táblába kerül, nem minden sorba."""
    lines = [l for l in text.splitlines() if l.strip() and not l.startswith("#")]
    head = [h.strip() for h in lines[0].split(";")]
    keep = [i for i, h in enumerate(head) if h and not h.startswith("Q_") and h != "EOR"
            and h not in ("Time", "StationNumber", "StationName", "Latitude", "Longitude", "Elevation")]
    fields = [head[i] for i in keep]
    ix = {h: i for i, h in enumerate(head)}
    rows, stations = {}, {}
    for line in lines[1:]:
        c = [x.strip() for x in line.split(";")]
        if len(c) < len(head) - 1:
            continue
        t, sid = c[ix["Time"]], c[ix["StationNumber"]]
        stations[sid] = {
            "name": c[ix["StationName"]],
            "lat": float(c[ix["Latitude"]]), "lon": float(c[ix["Longitude"]]),
            "elev": float(c[ix["Elevation"]]),
        }
        rows[(t, sid)] = [c[i] for i in keep]
    return fields, rows, stations


def merge_obs_day(path, fields, new_rows):
    """Napi fájl összefésülése: a későbbi letöltés felülírja ugyanazt az
    (időpont, állomás) sort (a forrás 24 órán belül javíthat)."""
    existing = {}
    if path.exists():
        lines = read_text_xz(path).splitlines()
        old_fields = lines[0].split(";")[2:]
        for line in lines[1:]:
            c = line.split(";")
            vals = dict(zip(old_fields, c[2:]))
            existing[(c[0], c[1])] = [vals.get(f, "-999") for f in fields]
    existing.update(new_rows)
    out = ["time;station;" + ";".join(fields)]
    for (t, sid) in sorted(existing):
        out.append(f"{t};{sid};" + ";".join(existing[(t, sid)]))
    write_text_xz(path, "\n".join(out) + "\n")
    return len(existing)


def collect_obs(data, state, kind, base, prefix):
    seen = set(state.get(f"seen_{kind}", []))
    names = listing(base, rf'{prefix}_\d{{14}}\.csv\.zip')
    todo = [n for n in names if n not in seen]
    log(f"[obs-{kind}] {len(names)} fájl a forrásban, {len(todo)} új")
    all_fields, by_day, stations = None, {}, {}
    def fetch(name):
        return name, unzip_single(http_get(base + name)).decode("utf-8", "replace")
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(fetch, todo))
    for name, text in sorted(results):  # időrendben: a későbbi javítás nyer
        fields, rows, st = parse_obs_csv(text)
        if all_fields is None:
            all_fields = fields
        elif fields != all_fields:
            # mezőváltozás: az új sorokat a régi mezőnevekre képezzük
            rows = {k: [dict(zip(fields, v)).get(f, "-999") for f in all_fields] for k, v in rows.items()}
        stations.update(st)
        for (t, sid), vals in rows.items():
            by_day.setdefault(t[:8], {})[(t, sid)] = vals
        seen.add(name)
    for day, rows in sorted(by_day.items()):
        path = data / f"obs-{kind}" / day[:4] / day[4:6] / f"{day[:4]}-{day[4:6]}-{day[6:]}.csv.xz"
        n = merge_obs_day(path, all_fields, rows)
        log(f"[obs-{kind}] {path.name}: {n} sor")
    cutoff = (utcnow() - dt.timedelta(days=SEEN_KEEP_DAYS)).strftime("%Y%m%d")
    state[f"seen_{kind}"] = sorted(n for n in seen if re.search(r"_(\d{8})", n).group(1) >= cutoff)
    return stations


def collect_meta(data, state):
    hashes = state.setdefault("meta_hashes", {})
    for url in META_FILES:
        raw = http_get(url)
        name = url.rsplit("/", 1)[1]
        h = hashlib.sha256(raw).hexdigest()
        if hashes.get(name) != h:
            day = utcnow().strftime("%Y-%m-%d")
            (data / "meta").mkdir(parents=True, exist_ok=True)
            (data / "meta" / f"{day}_{name}").write_bytes(raw)
            hashes[name] = h
            log(f"[meta] új változat: {name}")


def collect_frontcode(data, state):
    path = data / "frontcode.csv"
    codes = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines()[1:]:
            d, c = line.split(";")
            codes[d] = int(c)
    urls = [FRONT_RECENT] + ([] if state.get("frontcode_hist") else [FRONT_HIST])
    # sorrend: archívum, mai fájl, végül a recent zip (a lezárt napokra az a
    # hiteles, ha a mai kódot utólag javítják)
    sources = [(u, True) for u in reversed(urls)]
    sources.insert(len(sources) - 1, (FRONT_TODAY, False))
    for url, zipped in sources:
        raw = http_get(url)
        text = (unzip_single(raw) if zipped else raw).decode("latin-1")
        for line in text.splitlines():
            m = re.match(r"\s*(\d{4}-\d{2}-\d{2})\s*;\s*(-?\d+)\s*;", line)
            if m and int(m.group(2)) != -999:
                codes[m.group(1)] = int(m.group(2))
    state["frontcode_hist"] = True
    path.write_text("date;frontcode\n" + "".join(f"{d};{codes[d]}\n" for d in sorted(codes)), encoding="utf-8")
    last = max(codes)
    log(f"[frontcode] {len(codes)} nap, utolsó: {last} = {codes[last]}")


# ---------------------------------------------------------------- pontok

def update_points(data, stations):
    path = data / "points.json"
    pts = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"grid": [], "stations": {}}
    pts["grid"] = [[la, lo] for la in GRID_LATS for lo in GRID_LONS]
    for sid, s in stations.items():
        pts["stations"][sid] = s
    pts["stations"] = dict(sorted(pts["stations"].items()))
    path.write_text(json.dumps(pts, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return pts


def point_list(pts):
    """[(azonosító, lat, lon)]: a rácspontok "g:lat,lon", az állomások "s:szám"."""
    out = [(f"g:{la:.1f},{lo:.1f}", la, lo) for la, lo in pts["grid"]]
    out += [(f"s:{sid}", s["lat"], s["lon"]) for sid, s in pts["stations"].items()]
    return out


# ---------------------------------------------------------------- AROME

def read_netcdf(raw):
    from scipy.io import netcdf_file  # csak itt kell; a többi rész stdlib
    f = netcdf_file(io.BytesIO(raw), "r", mmap=False)
    attrs = {k: (v.item() if hasattr(v, "item") else v) for k, v in f._attributes.items()}
    names = [k for k in f.variables if f.variables[k].data.ndim >= 2]
    var = f.variables[names[0]]
    arr = var.data[0] if var.data.ndim == 3 else var.data
    fill = getattr(var, "_FillValue", None)
    unit = getattr(var, "units", b"")
    unit = unit.decode() if isinstance(unit, bytes) else str(unit)
    return names[0], arr.copy(), (float(fill) if fill is not None else None), unit, attrs


def sample_bilinear(arr, attrs, points, fill):
    """A rács első sora a legészakibb (La1), szélessége lefelé Dy-onként csökken;
    oszlop: Lo1-től keletre Dx-enként. Kívül eső pont: None."""
    lo1, la1 = float(attrs["Lo1"]), float(attrs["La1"])
    dx, dy = float(attrs["Dx"]), float(attrs["Dy"])
    ny, nx = arr.shape
    out = []
    for _, lat, lon in points:
        fy, fx = (la1 - lat) / dy, (lon - lo1) / dx
        y0, x0 = int(fy), int(fx)
        if fy < 0 or fx < 0 or y0 + 1 >= ny or x0 + 1 >= nx:
            out.append(None)
            continue
        wy, wx = fy - y0, fx - x0
        q = [arr[y0, x0], arr[y0, x0 + 1], arr[y0 + 1, x0], arr[y0 + 1, x0 + 1]]
        if fill is not None and any(abs(v - fill) < 1e-3 for v in q):
            out.append(None)
            continue
        v = (q[0] * (1 - wx) + q[1] * wx) * (1 - wy) + (q[2] * (1 - wx) + q[3] * wx) * wy
        out.append(float(v))
    return out


def arome_runs():
    """{futás: {változó: {előrejelzési óra}}} a négy ciklus-mappa listájából."""
    runs = {}
    for cyc in AROME_CYCLES:
        for name in listing(AROME + cyc + "/", r"AROME-[A-Za-z0-9_]+-\d{8}_\d{4}\+\d{5}\.nc\.zip"):
            m = re.match(r"AROME-([A-Za-z0-9_]+)-(\d{8})_(\d{2})00\+(\d{3})00\.nc\.zip", name)
            if not m:
                continue
            var, day, hh, lead = m.group(1), m.group(2), m.group(3), int(m.group(4))
            runs.setdefault(f"{day}_{hh}", {}).setdefault(var, set()).add(lead)
    return runs


def collect_arome(data, state, pts, only_vars=None, max_runs=4):
    done = set(state.get("arome_done", []))
    runs = arome_runs()
    points = point_list(pts)
    ids = [p[0] for p in points]
    todo = []
    for run, vars_ in sorted(runs.items()):
        if run in done:
            continue
        dyn = {v: l for v, l in vars_.items() if v not in AROME_STATIC}
        if not dyn or any(set(AROME_LEADS) - l for l in dyn.values()):
            log(f"[arome] {run}: még nem teljes, kihagyva")
            continue
        todo.append((run, vars_))
    log(f"[arome] elérhető futások: {sorted(runs)}; feldolgozandó: {[r for r, _ in todo][-max_runs:]}")
    for run, vars_ in todo[-max_runs:]:
        day, hh = run.split("_")
        cyc_url = f"{AROME}{hh}/"
        dyn_vars = sorted(v for v in vars_ if v not in AROME_STATIC and (not only_vars or v in only_vars))
        jobs = [(v, l) for v in dyn_vars for l in AROME_LEADS]
        static_path = data / "arome" / "static.json"
        if not static_path.exists():
            jobs += [(v, 0) for v in sorted(AROME_STATIC & set(vars_))]
        t0 = time.time()

        def fetch(job):
            v, lead = job
            raw = unzip_single(http_get(f"{cyc_url}AROME-{v}-{run}00+{lead:03d}00.nc.zip"))
            _, arr, fill, unit, attrs = read_netcdf(raw)
            return v, lead, sample_bilinear(arr, attrs, points, fill), unit, attrs

        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(fetch, jobs))
        values, units, static, geom = {}, {}, {}, None
        for v, lead, samples, unit, attrs in results:
            geom = geom or {k: attrs[k] for k in ("Lo1", "La1", "Dx", "Dy", "Nx", "Ny") if k in attrs}
            dec = arome_decimals(v)
            rounded = [None if s is None else round_to(s, dec) for s in samples]
            if v in AROME_STATIC:
                static[v] = rounded
                units[v] = unit
                continue
            units[v] = unit
            values.setdefault(v, [[None] * len(AROME_LEADS) for _ in points])
            for i, s in enumerate(rounded):
                values[v][i][lead] = s
        if static:
            static_obj = {"ids": ids, "units": {k: units[k] for k in static}, "vars": static, "grid": geom}
            static_path.parent.mkdir(parents=True, exist_ok=True)
            static_path.write_text(json.dumps(static_obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        out = {
            "source": "HungaroMet AROME (odp.met.hu)", "run": f"{day[:4]}-{day[4:6]}-{day[6:]}T{hh}:00:00Z",
            "leads_h": AROME_LEADS, "ids": ids, "units": {v: units[v] for v in values}, "grid": geom,
            "vars": values,
        }
        path = data / "arome" / day[:4] / day[4:6] / f"{run}.json.xz"
        write_json_xz(path, out)
        if not only_vars:  # részleges (teszt) futást nem jelölünk késznek
            done.add(run)
        log(f"[arome] {run}: {len(values)} változó, {len(jobs)} fájl, {time.time() - t0:.0f} mp -> {path.relative_to(data)}")
    keep = sorted(done)[-40:]  # a forrás úgyis csak a legutóbbiakat tartja
    state["arome_done"] = keep


# ---------------------------------------------------------------- Open-Meteo

def openmeteo_request(chunk, hourly=OPENMETEO_HOURLY, days=3):
    q = (f"{OPENMETEO_URL}?latitude={','.join(f'{p[1]:.4f}' for p in chunk)}"
         f"&longitude={','.join(f'{p[2]:.4f}' for p in chunk)}"
         f"&hourly={','.join(hourly)}&past_days=1&forecast_days={days}"
         f"&timezone=GMT&wind_speed_unit=ms")
    return json.loads(http_get(q, timeout=90))


def collect_openmeteo(data, pts, fixture=None, long=False):
    """Rövid (3 nap, minden pont, 14 változó, a modellek méréséhez) vagy
    hosszú (16 nap, a nyomásmérő állomások, a front-jelző bemenetei)."""
    hourly = OPENMETEO_LONG_HOURLY if long else OPENMETEO_HOURLY
    days = OPENMETEO_LONG_DAYS if long else 3
    subdir = "openmeteo-long" if long else "openmeteo"
    points = point_list(pts)
    if long:
        points = [p for p in points if p[0].startswith("s:") and p[0][2:] in P0_STATIONS]
    responses = []
    if fixture:
        responses = json.loads(Path(fixture).read_text(encoding="utf-8"))
        responses = responses if isinstance(responses, list) else [responses]
    else:
        for i in range(0, len(points), OPENMETEO_CHUNK):
            r = openmeteo_request(points[i:i + OPENMETEO_CHUNK], hourly, days)
            responses += r if isinstance(r, list) else [r]
            time.sleep(2)
    if len(responses) != len(points):
        raise RuntimeError(f"Open-Meteo: {len(points)} pontra {len(responses)} válasz")
    times = responses[0]["hourly"]["time"]
    vars_, elev, units = {v: [] for v in hourly}, [], responses[0].get("hourly_units", {})
    for r in responses:
        h = r["hourly"]
        if h["time"] != times:
            raise RuntimeError("Open-Meteo: eltérő időtengely a pontok között")
        elev.append(r.get("elevation"))
        for v in hourly:
            vars_[v].append(h.get(v))
    now = utcnow()
    out = {
        "source": "Open-Meteo.com (best_match)", "fetched_at": iso(now), "times": times,
        "ids": [p[0] for p in points], "elevation": elev,
        "units": {v: units.get(v) for v in hourly}, "vars": vars_,
    }
    path = data / subdir / now.strftime("%Y") / now.strftime("%m") / f"{now.strftime('%Y%m%d_%H')}.json.xz"
    write_json_xz(path, out)
    log(f"[{subdir}] {len(points)} pont, {len(times)} óra -> {path.relative_to(data)}")


# ---------------------------------------------------------------- fő

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--data", required=True, help="a front-data ág munkapéldánya")
    ap.add_argument("--arome-vars", help="csak ezek az AROME-változók (teszthez), vesszővel")
    ap.add_argument("--arome-max-runs", type=int, default=4)
    ap.add_argument("--openmeteo-fixture", help="Open-Meteo válasz fájlból, hálózat nélkül (teszt)")
    ap.add_argument("--only", help="csak ezek a források, vesszővel: obs-1h,obs-10m,meta,frontcode,arome,openmeteo,openmeteo-long")
    args = ap.parse_args()

    data = Path(args.data)
    data.mkdir(parents=True, exist_ok=True)
    state_path = data / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    status = state.setdefault("sources", {})
    only = set(args.only.split(",")) if args.only else None
    use_om = bool(args.openmeteo_fixture) or os.environ.get("FRONT_OPENMETEO") == "1"
    failed = []

    def run(name, fn):
        if only and name not in only:
            return None
        try:
            res = fn()
            status[name] = {**status.get(name, {}), "ok_at": iso(utcnow()), "error": None}
            return res
        except Exception as err:
            log(f"HIBA [{name}]: {err}")
            status[name] = {**status.get(name, {}), "error": str(err)[:300], "error_at": iso(utcnow())}
            failed.append(name)
            return None

    stations = {}
    stations.update(run("obs-1h", lambda: collect_obs(data, state, "1h", OBS_1H, "HABP_1H_SYNOP")) or {})
    stations.update(run("obs-10m", lambda: collect_obs(data, state, "10m", OBS_10M, "HABP_10M_SYNOP")) or {})
    run("meta", lambda: collect_meta(data, state))
    run("frontcode", lambda: collect_frontcode(data, state))
    pts = update_points(data, stations)
    log(f"[pontok] {len(pts['grid'])} rácspont, {len(pts['stations'])} állomás")
    only_vars = set(args.arome_vars.split(",")) if args.arome_vars else None
    run("arome", lambda: collect_arome(data, state, pts, only_vars, args.arome_max_runs))
    if use_om:
        run("openmeteo", lambda: collect_openmeteo(data, pts, args.openmeteo_fixture))
        if not args.openmeteo_fixture:
            run("openmeteo-long", lambda: collect_openmeteo(data, pts, long=True))
    else:
        log("[openmeteo] kihagyva (csak az Actionben, FRONT_OPENMETEO=1)")

    state["last_run"] = iso(utcnow())
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if failed:
        log(f"HIBA: sikertelen források: {', '.join(failed)}")
        sys.exit(1)
    log("kész")


if __name__ == "__main__":
    main()
