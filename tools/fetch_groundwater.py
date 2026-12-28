#!/usr/bin/env python3
"""Talajvíz-adatok lekérése a vízügy nyilvános térképszerveréről (csak standard könyvtár).

Forrás: OVF / vízügyi igazgatóságok, https://terkeptar.vizugy.hu (ArcGIS REST,
ugyanaz, amiből a vizhiany.vizugy.hu "Aszálytérkép" dolgozik). Előzetes,
ellenőrizetlen mérések. Három adatkészlet:

1. Talajvízkutak (Vizugy_hu_old/Talajvizkutak, ~685 kút): a legutóbbi mért
   vízszint (cm a terep alatt, nagyobb szám = mélyebben van a víz), a mérés
   időpontja, a 30 éves havi átlag, és a Last_week_diff: a múlt heti átlag
   eltérése a 30 éves havi átlagtól (cm, negatív = mélyebben van a víz, mint
   szokott; ellenőrizve: AktHaviAtlag - Vizallas ~ Last_week_diff).
2. Sekély talajvíz-készlet (Vizugy_hu_old/Talajvizkeszlet, 29 víztest): havi
   vízkészlet 2021-től (km³) és a 30 éves havi átlag (km³); a víztestenkénti
   eltérés millió m³-ben.
3. Vízhiány-körzetek (87 db): az elrendelt vízhiány-fokozat
   (Vizugy_hu_old/Vizhiany_korzetek_VIR_fokozatok), és a felső talajrétegek
   hasznosítható nedvessége körzetenként (Vizugy_hu/Vizhiany_felso_talajretegekben_web,
   %; a forrás nem ad hozzá dátumot, ezért mi jegyezzük, mikor változott).

Kimenet:
  data/talajviz.json                 a weboldal által olvasott pillanatkép
  data/talajviz-history/<év>.json    kutanként a mért vízszintek (mérésnap -> cm),
                                     mert a forrás csak a legutóbbit adja
  data/vizhiany-korzetek.json        a körzetek egyszerűsített határa (csak ha
                                     hiányzik, vagy --refresh-geometry)

A vizugy.hu szerverei hiányos tanúsítványláncot küldenek. A lánc
(e-Szigno RSA OV TLS CA 2026 -> e-Szigno RSA TLS Root CA 2025, a Microsec
e-Szigno Root CA 2009 keresztaláírásával -> Microsec e-Szigno Root CA 2009, ez
a Mozilla-listán is rajta van) a tools/certs/e-szigno-chain.pem-ben van, a
rendszer gyökértanúsítványai MELLÉ töltve. A teljes, gyökérig ellenőrzött
lánc kell: a Python 3.13+ a köztest már végpontnak is elfogadná
(VERIFY_X509_PARTIAL_CHAIN), a GitHub-futó régebbi Pythonja nem, ezért
csak a köztessel ott elhasalt. Az ellenőrzést kikapcsolni tilos.

Használat (a repó gyökeréből):
  python3 tools/fetch_groundwater.py
  python3 tools/fetch_groundwater.py --refresh-geometry
  python3 tools/fetch_groundwater.py --offline DIR   # teszt: DIR/*.json nyers válaszok
Hibánál nem 0 kóddal lép ki, és a meglévő fájlokat nem írja felül.
"""

import argparse
import datetime
import json
import ssl
import statistics
import sys
import time
import urllib.parse
import urllib.request
import zoneinfo
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CA_EXTRA = ROOT / "tools" / "certs" / "e-szigno-chain.pem"
BASE = "https://terkeptar.vizugy.hu/server/rest/services"
WELLS_LAYER = "Vizugy_hu_old/Talajvizkutak/MapServer/0"
STORAGE_LAYER = "Vizugy_hu_old/Talajvizkeszlet/MapServer/3"
VIR_LAYER = "Vizugy_hu_old/Vizhiany_korzetek_VIR_fokozatok/MapServer/0"
TOPSOIL_LAYER = "Vizugy_hu/Vizhiany_felso_talajretegekben_web/MapServer/2"

OUT = ROOT / "data" / "talajviz.json"
HISTORY_DIR = ROOT / "data" / "talajviz-history"
GEOMETRY_OUT = ROOT / "data" / "vizhiany-korzetek.json"

TZ = zoneinfo.ZoneInfo("Europe/Budapest")
MONTH_KEYS = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sze", "okt", "nov", "dec"]
FRESH_DAYS = 14          # ennél régebbi kútmérés nem számít bele az országos képbe
SOURCE = {
    "name": "OVF / vízügyi igazgatóságok",
    "url": "https://vizhiany.vizugy.hu",
    "note": "előzetes, ellenőrizetlen mérések",
}

_ctx = None


def ssl_context():
    global _ctx
    if _ctx is None:
        _ctx = ssl.create_default_context()
        _ctx.load_verify_locations(cafile=str(CA_EXTRA))
    return _ctx


def query(layer, params, offline=None, name=None):
    if offline:
        return json.loads((Path(offline) / f"{name}.json").read_text())
    q = urllib.parse.urlencode({"f": "json", **params})
    req = urllib.request.Request(f"{BASE}/{layer}/query?{q}", headers={"User-Agent": "holazeso-groundwater"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60, context=ssl_context()) as resp:
                data = json.loads(resp.read())
            if "error" in data:
                raise RuntimeError(f"{layer}: {data['error']}")
            return data
        except Exception:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def plain(attrs):
    """A join-olt mezőnevek elejét ("Tabla.Mezo") levágjuk."""
    return {k.split(".")[-1]: v for k, v in attrs.items()}


def ms_to_date(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).astimezone(TZ).date()


# --- 1. Kutak -----------------------------------------------------------------

def fetch_wells(offline):
    fields = ["TorzsSzam", "AllomasNev", "TelepulesNev", "AdatgazdaNev", "Vizallas", "Idopont",
              "Last_week_diff", "AktHaviAtlag", "Kutmelyseg"]
    data = query(WELLS_LAYER, {"where": "1=1", "outFields": ",".join(fields), "returnGeometry": "true",
                               "outSR": "4326", "resultRecordCount": "2000"}, offline, "wells")
    wells = []
    for f in data["features"]:
        a = f["attributes"]
        g = f.get("geometry") or {}
        if a.get("TorzsSzam") is None or g.get("x") is None:
            continue
        w = {
            "id": str(a["TorzsSzam"]),
            "name": (a.get("AllomasNev") or "").strip(),
            "town": (a.get("TelepulesNev") or "").strip(),
            "owner": (a.get("AdatgazdaNev") or "").strip(),
            "lat": round(g["y"], 4),
            "lon": round(g["x"], 4),
            "level_cm": a.get("Vizallas"),
            "date": ms_to_date(a["Idopont"]).isoformat() if a.get("Idopont") else None,
            "dev_cm": a.get("Last_week_diff"),
            "avg_cm": a.get("AktHaviAtlag"),
            "well_depth_cm": a.get("Kutmelyseg"),
        }
        wells.append(w)
    if len(wells) < 300:
        raise RuntimeError(f"gyanúsan kevés kút: {len(wells)}")
    wells.sort(key=lambda w: w["id"])
    return wells


def wells_summary(wells, today):
    fresh = [w for w in wells
             if w["date"] and w["level_cm"] is not None
             and (today - datetime.date.fromisoformat(w["date"])).days <= FRESH_DAYS]
    devs = [w["dev_cm"] for w in fresh if w["dev_cm"] is not None]
    levels = [w["level_cm"] for w in fresh]
    newest = max((w["date"] for w in wells if w["date"]), default=None)
    return {
        "wells_total": len(wells),
        "wells_fresh": len(fresh),
        "fresh_days": FRESH_DAYS,
        "newest_measurement": newest,
        "median_level_cm": round(statistics.median(levels)) if levels else None,
        "median_dev_cm": round(statistics.median(devs)) if devs else None,
        "with_dev": len(devs),
        "lower_than_usual": sum(1 for d in devs if d <= -20),
        "near_usual": sum(1 for d in devs if -20 < d < 20),
        "higher_than_usual": sum(1 for d in devs if d >= 20),
    }


def update_history(wells):
    """Kutanként mérésnap -> cm, évenkénti fájlban. Csak új mérésnapot ír hozzá."""
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    by_year = {}
    for w in wells:
        if not w["date"] or w["level_cm"] is None:
            continue
        by_year.setdefault(w["date"][:4], []).append(w)
    for year, ws in by_year.items():
        path = HISTORY_DIR / f"{year}.json"
        hist = json.loads(path.read_text()) if path.exists() else {"wells": {}}
        for w in ws:
            hist["wells"].setdefault(w["id"], {})[w["date"]] = w["level_cm"]
        write_history(path, hist)


def write_history(path, hist):
    # Soronként egy kút: olvasható, kicsi git-diff.
    ids = sorted(hist["wells"])
    lines = [f"  {json.dumps(i)}: {json.dumps(dict(sorted(hist['wells'][i].items())), separators=(',', ':'))}"
             for i in ids]
    text = '{\n "unit": "cm a terep alatt",\n "wells": {\n' + ",\n".join(lines) + "\n }\n}\n"
    if not path.exists() or path.read_text() != text:
        path.write_text(text)


# --- 2. Talajvízkészlet -------------------------------------------------------

def fetch_storage(offline):
    rows, offset = [], 0
    while True:
        data = query(STORAGE_LAYER, {"where": "1=1", "outFields": "*", "returnGeometry": "false",
                                     "orderByFields": "TalajvizKeszlet_idosor.Datum,TalajvizKeszlet_idosor.Azon",
                                     "resultOffset": str(offset), "resultRecordCount": "1000"},
                     offline, f"storage-{offset}")
        feats = data.get("features", [])
        rows += [plain(f["attributes"]) for f in feats]
        if len(feats) < 1000:
            break
        offset += 1000
        if offset > 20000:
            raise RuntimeError("talajvízkészlet: túl sok sor")

    bodies = {}
    by_month = {}
    for r in rows:
        if r.get("Datum") is None or r.get("Vizkeszlet_m3") is None:
            continue
        # A Datum a hónap első napja UTC 00:00 körül; Budapesten akár az előző
        # nap estéje is lehet, ezért a hónapot +12 órával vesszük.
        d = (datetime.datetime.fromtimestamp(r["Datum"] / 1000 + 43200, datetime.timezone.utc)).date()
        month = f"{d.year}-{d.month:02d}"
        code = r["Rendszam"]
        bodies.setdefault(code, {
            "code": code,
            "name": r.get("FIRST_NAME") or r.get("Viztest_felirat"),
            "basin": r.get("Vizgyujto_Nev"),
            "avg30_km3": [r.get(f"Vol_30eves_{m}_por_km3") for m in MONTH_KEYS],
        })
        by_month.setdefault(month, {})[code] = r["Vizkeszlet_m3"]

    n_bodies = len(bodies)
    months = sorted(m for m, v in by_month.items() if len(v) == n_bodies)
    if not months or n_bodies < 20:
        raise RuntimeError(f"talajvízkészlet: hiányos adat ({n_bodies} víztest)")
    total, avg30 = [], []
    for m in months:
        mi = int(m[5:]) - 1
        total.append(round(sum(by_month[m].values()), 3))
        avg30.append(round(sum(b["avg30_km3"][mi] for b in bodies.values()), 3))
    last = months[-1]
    li = int(last[5:]) - 1
    body_list = []
    for b in bodies.values():
        cur = by_month[last][b["code"]]
        body_list.append({
            "code": b["code"], "name": b["name"], "basin": b["basin"],
            "km3": round(cur, 4), "avg30_km3": round(b["avg30_km3"][li], 4),
            "dev_mcm": round((cur - b["avg30_km3"][li]) * 1000, 1),
        })
    body_list.sort(key=lambda b: b["dev_mcm"])
    return {
        "unit": "km³ (a sekély víztestek pórusaiban tárolt víz)",
        "bodies_count": n_bodies,
        "months": months,
        "total_km3": total,
        "avg30_km3": avg30,
        "latest_month": last,
        "latest_dev_km3": round(total[-1] - avg30[-1], 3),
        "bodies": body_list,
    }


# --- 3. Vízhiány-körzetek -----------------------------------------------------

def fetch_districts(offline, prev):
    vir = query(VIR_LAYER, {"where": "1=1", "outFields": "*", "returnGeometry": "false"}, offline, "vir")
    top = query(TOPSOIL_LAYER, {"where": "1=1", "outFields": "*", "returnGeometry": "false"}, offline, "topsoil")
    moist = {}
    for f in top["features"]:
        a = plain(f["attributes"])
        if a.get("kod") and a.get("MEAN") is not None:
            moist[a["kod"].strip()] = round(a["MEAN"])
    out = []
    for f in vir["features"]:
        a = plain(f["attributes"])
        kod = (a.get("kod") or "").strip()
        if not kod:
            continue
        level = a.get("Fokozat")
        out.append({
            "code": kod,
            "name": a.get("nev"),
            "vizig": a.get("vizig"),
            "level": level if level and level != "-" else None,
            "level_since": ms_to_date(a["Idopont"]).isoformat() if a.get("Idopont") else None,
            "topsoil_pct": moist.get(kod),
        })
    if len(out) < 50:
        raise RuntimeError(f"vízhiány-körzetek: gyanúsan kevés ({len(out)})")
    out.sort(key=lambda d: d["code"])
    # A felső talajréteg adatához a forrás nem ad dátumot: azt jegyezzük,
    # mikor változott utoljára nálunk (a dashboard ebből látja, ha beragadt).
    sig = json.dumps(moist, sort_keys=True)
    prev_top = (prev or {}).get("topsoil", {})
    changed = prev_top.get("changed_on") if prev_top.get("signature") == sig else None
    return out, {"signature": sig, "changed_on": changed}


def fetch_geometry(offline):
    data = query(VIR_LAYER, {"where": "1=1", "outFields": "vizhiany_korzetek.kod", "returnGeometry": "true",
                             "outSR": "4326", "maxAllowableOffset": "0.01", "geometryPrecision": "3"},
                 offline, "geometry")
    out = {}
    for f in data["features"]:
        kod = (plain(f["attributes"]).get("kod") or "").strip()
        rings = (f.get("geometry") or {}).get("rings")
        if kod and rings:
            out[kod] = rings
    if len(out) < 50:
        raise RuntimeError("körzethatárok: gyanúsan kevés")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", help="nyers válaszok mappája (teszthez)")
    ap.add_argument("--refresh-geometry", action="store_true")
    args = ap.parse_args()

    prev = json.loads(OUT.read_text()) if OUT.exists() else None
    now = datetime.datetime.now(TZ)
    today = now.date()

    wells = fetch_wells(args.offline)
    storage = fetch_storage(args.offline)
    districts, topsoil = fetch_districts(args.offline, prev)
    if topsoil["changed_on"] is None:
        topsoil["changed_on"] = today.isoformat()

    if args.refresh_geometry or not GEOMETRY_OUT.exists():
        geom = fetch_geometry(args.offline)
        GEOMETRY_OUT.write_text(json.dumps({"source": SOURCE["name"], "districts": geom},
                                           ensure_ascii=False, separators=(",", ":")) + "\n")

    snapshot = {
        "source": SOURCE,
        "wells_summary": wells_summary(wells, today),
        "wells": wells,
        "storage": storage,
        "districts": districts,
        "topsoil": topsoil,
    }
    # A generated_at csak akkor változik, ha az adat is: így egy változatlan
    # napon nincs kommit (és nincs fölösleges Pages-deploy).
    body = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
    prev_body = json.dumps({k: v for k, v in (prev or {}).items() if k not in ("generated_at", "checked_at")},
                           ensure_ascii=False, sort_keys=True)
    snapshot["generated_at"] = prev["generated_at"] if prev and body == prev_body else now.isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
    if not OUT.exists() or OUT.read_text() != text:
        OUT.write_text(text)
    update_history(wells)

    s = snapshot["wells_summary"]
    print(f"kutak: {s['wells_total']} (friss: {s['wells_fresh']}, legújabb: {s['newest_measurement']}), "
          f"medián eltérés: {s['median_dev_cm']} cm; készlet {storage['latest_month']}: "
          f"{storage['total_km3'][-1]} km³ (30 éves átlag {storage['avg30_km3'][-1]}); "
          f"körzetek: {len(districts)}, fokozatban: {sum(1 for d in districts if d['level'])}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"HIBA: {exc}", file=sys.stderr)
        sys.exit(1)
