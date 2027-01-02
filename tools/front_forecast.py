"""Front-jelző futtatása a mérésekre és az előrejelzésekre (front-modell, 3. lépés).

A front-data ág munkapéldányából (ld. front_collect.py) dolgozik:
  - mérés:      obs-1h/ napi fájlok (az elmúlt napok);
  - AROME:      a legújabb arome/ futás;
  - Open-Meteo: a legújabb openmeteo-long/ (16 napos) lekérés, ha nincs,
                az openmeteo/ (3 napos).

Forrásonként összerak egy órás állomási idősort: a már lezajlott órákra a
mérést, utána az előrejelzést. Erre futtatja a tools/front_model.json
modelljét helyi (UTC+1) naponként. Kimenet:
  forecast/YYYY/MM/<YYYYMMDD_HH>.json  minden futás eredménye (ebből lesz a
                                       pontosságmérés: mit mondott előre,
                                       és mi lett belőle);
  front-latest.json                    a legutóbbi, ebből épül a kártya.

A sparse checkout miatt a legújabb AROME- és Open-Meteo-fájl nem mindig van
a munkakönyvtárban; ilyenkor git show-val olvassuk a front-data ág
commitjából (a részleges klón a blobot igény szerint tölti le).

  python3 tools/front_forecast.py --data ../front-data
"""
import argparse
import csv
import datetime as dt
import io
import json
import lzma
import pathlib
import subprocess
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import front_model as fm  # noqa: E402

DAYS_BACK = 15     # ennyi lezajlott nap a mérésekből (a kártya görbéje 2 hétre néz vissza)
DAYS_AHEAD = 17    # ma és a következő napok (amennyit az előrejelzés lefed)
MAX_MISSING = 4    # ennél több hiányzó jellemzőnél a napra nincs becslés
SERIES_KEYS = ("p0",)  # a kártya görbéje; a többi jellemző a napi becslésben van


def utc(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ" if s.endswith("Z") else "%Y-%m-%dT%H:%M")


class Store:
    """A munkakönyvtár, és ha git-repó, a HEAD commit fájljai."""

    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.git = (self.root / ".git").exists()

    def _git(self, *args, text=True):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=text).stdout

    def names(self, prefix):
        out = {str(p.relative_to(self.root)) for p in (self.root / prefix).rglob("*.json.xz")}
        if self.git and subprocess.run(["git", "-C", str(self.root), "rev-parse", "-q", "--verify", "HEAD"],
                                       capture_output=True).returncode == 0:
            out |= set(self._git("ls-tree", "-r", "--name-only", "HEAD", prefix + "/").split())
        return sorted(n for n in out if n.endswith(".json.xz") and not n.endswith("static.json.xz")
                      and "static" not in pathlib.Path(n).name)

    def read(self, name):
        p = self.root / name
        raw = p.read_bytes() if p.exists() else self._git("show", f"HEAD:{name}", text=False)
        return json.loads(lzma.decompress(raw))


def read_obs(root, t0, n, sidx):
    """obs-1h napi fájlok -> [állomás, VARS, óra]; visszaadja az utolsó mért órát is."""
    A = np.full((len(sidx), len(fm.VARS), n), np.nan, np.float32)
    last = -1
    for d in range((n + 23) // 24 + 1):
        day = (t0 + dt.timedelta(days=d)).date()
        p = root / "obs-1h" / f"{day:%Y}" / f"{day:%m}" / f"{day.isoformat()}.csv.xz"
        if not p.exists():
            continue
        r = csv.reader(io.StringIO(lzma.decompress(p.read_bytes()).decode("utf-8")), delimiter=";")
        head = next(r)
        cols = [(fm.VI[v], head.index(v)) for v in fm.VARS if v in head]
        for row in r:
            si = sidx.get(row[1].strip())
            if si is None:
                continue
            i = int((dt.datetime.strptime(row[0], "%Y%m%d%H%M") - t0).total_seconds() // 3600)
            if not 0 <= i < n:
                continue
            for vi, ci in cols:
                x = row[ci].strip()
                if x and x != "-999":
                    try:
                        A[si, vi, i] = float(x)
                    except ValueError:
                        pass
            if np.isfinite(A[si, fm.VI["p0"], i]):
                last = max(last, i)
    return A, last


def put(A, si, i, p0, t, rh, ws, wd, gust, rain):
    for k, v in (("p0", p0), ("t", t), ("ta", t), ("u", rh), ("fs", ws), ("fsd", wd), ("fx", gust), ("r", rain)):
        if v is not None:
            A[si, fm.VI[k], i] = v


def fill_arome(A, ar, t0, n, sidx, after):
    run = utc(ar["run"])
    V = ar["vars"]
    for pi, pid in enumerate(ar["ids"]):
        si = sidx.get(pid[2:]) if pid.startswith("s:") else None
        if si is None:
            continue
        prev = None
        for li, lead in enumerate(ar["leads_h"]):
            g = lambda k: V[k][pi][li]
            pt = g("PrecTot")
            i = int((run + dt.timedelta(hours=lead) - t0).total_seconds() // 3600)
            rain = max(0.0, pt - prev) if pt is not None and prev is not None else None
            prev = pt
            if i <= after or not 0 <= i < n or g("mslpres") is None:
                continue
            u10, v10 = g("U10"), g("V10")
            rh = g("RelHum2")
            put(A, si, i, g("mslpres") / 100, g("T2") - 273.15,
                None if rh is None else (rh * 100 if rh <= 1.5 else rh),
                None if u10 is None else float(np.hypot(u10, v10)),
                None if u10 is None else float(np.rad2deg(np.arctan2(-u10, -v10)) % 360 or 360),
                g("Wgust"), rain)
    return run


def fill_openmeteo(A, om, t0, n, sidx, after):
    V = om["vars"]
    idx = [int((utc(t) - t0).total_seconds() // 3600) for t in om["times"]]
    for pi, pid in enumerate(om["ids"]):
        si = sidx.get(pid[2:]) if pid.startswith("s:") else None
        if si is None:
            continue
        for li, i in enumerate(idx):
            if i <= after or not 0 <= i < n:
                continue
            g = lambda k: V[k][pi][li]
            if g("pressure_msl") is None:
                continue
            put(A, si, i, g("pressure_msl"), g("temperature_2m"), g("relative_humidity_2m"),
                g("wind_speed_10m"), g("wind_direction_10m"), g("wind_gusts_10m"), g("precipitation"))
    return utc(om["fetched_at"])


def evaluate(A, t0, model, days):
    """Napi becslés és órás országos idősor egy összerakott tömbre."""
    H = fm.hourly(A)
    F = fm.daily(H, A.shape[2])
    F.update(fm.station_daily(A, A.shape[2]))
    pf, pt = fm.predict(F, model)
    out = {}
    for d in days:
        missing = sum(1 for k in model["features"] if not np.isfinite(F[k][d]))
        date = (t0 + dt.timedelta(days=d)).date().isoformat()
        if missing > MAX_MISSING:
            out[date] = None
            if missing < len(model["features"]):
                print(f"  {date}: {missing} jellemző hiányzik, nincs becslés", file=sys.stderr)
            continue
        out[date] = {"p_front": round(float(pf[d]), 3),
                     "p_type": dict(zip(fm.GROUP_NAMES, (round(float(x), 3) for x in pt[d]))),
                     "missing": missing}
    series = {k: [None if not np.isfinite(x) else round(float(x), 2) for x in H[k]] for k in SERIES_KEYS}
    return out, series


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True)
    ap.add_argument("--now", help="teszthez: a futás ideje (YYYY-MM-DDTHH:MMZ)")
    args = ap.parse_args(argv)
    root = pathlib.Path(args.data)
    store = Store(root)
    model = json.loads(fm.MODEL_JSON.read_text(encoding="utf-8"))
    now = (dt.datetime.strptime(args.now, "%Y-%m-%dT%H:%MZ") if args.now
           else dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))

    # helyi (UTC+1) napok: a "ma" helyi éjféltől; a tömb a DAYS_BACK+1 nappal
    # korábbi 00 UTC-től indul (12 óra tartalék a völgy-átvonuláshoz), és
    # DAYS_AHEAD+1 nappal később ér véget
    today = (now + dt.timedelta(hours=1)).date()
    t0 = dt.datetime.combine(today - dt.timedelta(days=DAYS_BACK + 1), dt.time())
    n = 24 * (DAYS_BACK + 1 + DAYS_AHEAD + 1)
    d_today = DAYS_BACK + 1
    sidx = {s: i for i, s in enumerate(fm.P0_STATIONS)}

    obs, last = read_obs(root, t0, n, sidx)
    if last < 0:
        print("nincs mérés az időszakra", file=sys.stderr)
        return 1
    result = {
        "issued": now.strftime("%Y-%m-%dT%H:%MZ"),
        "obs_until": (t0 + dt.timedelta(hours=last)).strftime("%Y-%m-%dT%H:%MZ"),
        "model": {"trained": model["trained"], "backtest": model["backtest"]["mean"]},
        "series_start": t0.strftime("%Y-%m-%dT%H:%MZ"),
        "sources": {},
    }
    days_obs = list(range(1, d_today))
    days_fc = list(range(d_today, d_today + DAYS_AHEAD))

    days, series = evaluate(obs, t0, model, days_obs + [d_today])
    result["sources"]["obs"] = {"days": days, "series": series}

    for name, prefixes, fill in (("arome", ("arome",), fill_arome),
                                 ("openmeteo", ("openmeteo-long", "openmeteo"), fill_openmeteo)):
        names = next((store.names(p) for p in prefixes if store.names(p)), [])
        if not names:
            continue
        src = store.read(names[-1])
        A = obs.copy()
        ref = fill(A, src, t0, n, sidx, last)
        if (now - ref).total_seconds() > 36 * 3600:
            print(f"[{name}] túl régi: {names[-1]}", file=sys.stderr)
            continue
        days, series = evaluate(A, t0, model, days_fc)
        # az előrejelzés végén túli napok nem kellenek (nem "hiányos", csak nincs)
        while days and list(days.values())[-1] is None:
            days.pop(list(days)[-1])
        result["sources"][name] = {"file": names[-1], "ref": ref.strftime("%Y-%m-%dT%H:%MZ"),
                                   "days": days, "series": series}

    fc_path = root / "frontcode.csv"
    if fc_path.exists():
        fc = fm.read_frontcode(fc_path)
        result["frontcode"] = {k: fc[k] for k in sorted(fc)[-DAYS_BACK - 1:]}

    text = json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n"
    out = root / "forecast" / f"{now:%Y}" / f"{now:%m}" / f"{now:%Y%m%d_%H}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    (root / "front-latest.json").write_text(text, encoding="utf-8")
    for src, v in result["sources"].items():
        print(src, {k: (None if x is None else x["p_front"]) for k, x in v["days"].items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
