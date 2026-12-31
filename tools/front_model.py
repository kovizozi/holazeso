"""Front-jelző: napi "fronthatás-szerűség" valószínűsége állomási idősorokból.

A modell bemenete a nyomásmérő (p0-s) HungaroMet-állomások órás idősora:
tengerszinti nyomás, hőmérséklet, relatív nedvesség, szél, széllökés,
csapadék. Ugyanezek a mennyiségek az AROME- és az Open-Meteo-előrejelzésben
is megvannak az állomások pontjain, így ugyanaz a jelző a mérésekre (mi
történt) és az előrejelzésekre (mi jön) is futtatható.

Kimenet helyi (UTC+1) naponként:
  - p_front: annak valószínűsége, hogy a nap "fronthatásos" a HungaroMet
    meteorológusának napi minősítése (frontcode != 1) szerint;
  - típus: nincs / meleg jellegű (2, 4) / hideg jellegű (3, 5) / kettős (6).

Tanítás és visszateszt (helyben, scikit-learn kell hozzá; az élesben futó
előrejelzéshez csak numpy):
  python3 tools/front_model.py fetch --hist ~/front-hist
  python3 tools/front_model.py fit --hist ~/front-hist --frontcode frontcode.csv

A fetch a 2022-12-01 és 2025-12-31 közti órás adatokat tölti le az
odp.met.hu historikus állomási archívumából (kb. 120 MB). A fit évenkénti
keresztvalidációt futtat (két évből tanul, a harmadikon mér), kiírja az
eredményt, majd mindhárom éven tanít, és a tools/front_model.json fájlba írja
az együtthatókat.
"""
import argparse
import concurrent.futures as cf
import csv
import datetime as dt
import io
import json
import pathlib
import re
import sys
import urllib.request
import warnings
import zipfile

import numpy as np

HIST_URL = "https://odp.met.hu/climate/observations_hungary/hourly/historical/"
UA = "holazeso-front-model/1.0"
VARS = ["t", "p", "p0", "u", "r", "fs", "fsd", "fx", "fxd", "we", "ta"]
VI = {v: i for i, v in enumerate(VARS)}
HIST_START = dt.datetime(2022, 12, 1)
HIST_END = dt.datetime(2026, 1, 1)
MODEL_JSON = pathlib.Path(__file__).with_name("front_model.json")
# frontcode -> csoport: 0 nincs, 1 meleg jellegű, 2 hideg jellegű, 3 kettős
GROUP = {1: 0, 2: 1, 4: 1, 3: 2, 5: 2, 6: 3}
GROUP_NAMES = ["nincs", "meleg", "hideg", "kettős"]
# Az állomások, amelyek tengerszinti nyomást (p0) is mérnek (2026-12-31).
P0_STATIONS = (
    "13711 15310 16204 16414 17809 23201 23703 24423 24510 24709 25820 26505 "
    "26514 27815 28700 33720 34233 34234 34429 34500 35116 35122 35315 35418 "
    "36100 36301 36500 36709 37402 37613 38305 38528 38537 39115 42708 43613 "
    "43617 44121 44214 44505 44527 44811 46214 46304 46400 47606 47710 48101 "
    "51705 52313 52523 52614 52733 52744 53101 53215 53521 54309 55211 55405 "
    "55507 56312 57202 57311 58116 62612 63101 63306 63413 63502 64310 64711 "
    "66522 72618"
).split()


# ---------------------------------------------------------------- jellemzők

def dewpoint(t, u):
    """Harmatpont (°C) hőmérsékletből (°C) és relatív nedvességből (%)."""
    a, b = 17.62, 243.12
    g = np.log(np.clip(u, 1, 100) / 100) + a * t / (b + t)
    return b * g / (a - g)


def shift(x, k):
    """Időtengely (utolsó tengely) menti eltolás NaN-feltöltéssel: k>0 a múltat hozza."""
    y = np.full_like(x, np.nan)
    if k > 0:
        y[..., k:] = x[..., :-k]
    elif k < 0:
        y[..., :k] = x[..., -k:]
    else:
        y[...] = x
    return y


def _nanagg(f, x, axis=0):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return f(x, axis)


def hourly(A):
    """Óránkénti országos jellemzők (állomások mediánja/aránya).

    A: [állomás, VARS, óra] tömb, az első óra 00 UTC.
    """
    p0, t, u = A[:, VI["p0"]], A[:, VI["t"]], A[:, VI["u"]]
    td = dewpoint(t, u)
    fs, fd = A[:, VI["fs"]], np.deg2rad(A[:, VI["fsd"]])
    uw, vw = -fs * np.sin(fd), -fs * np.cos(fd)
    r = A[:, VI["r"]]
    dp3 = p0 - shift(p0, 3)
    dp3f = shift(p0, -3) - p0
    trough = np.where(np.isnan(dp3) | np.isnan(dp3f), np.nan, (dp3 < -0.3) & (dp3f > 0.3))
    dT3, dTd3 = t - shift(t, 3), td - shift(td, 3)
    ang = np.rad2deg(np.arctan2(uw, vw))
    veer = (ang - shift(ang, 3) + 540) % 360 - 180
    veer[(fs < 1.5) | (shift(fs, 3) < 1.5)] = np.nan
    med = lambda x: _nanagg(np.nanmedian, x)
    pct = lambda x, q: _nanagg(lambda a, ax: np.nanpercentile(a, q, ax), x)
    return dict(
        p0=med(p0), dp3=med(dp3), adp3=med(np.abs(dp3)),
        trough=_nanagg(np.nanmean, trough), pstd=_nanagg(np.nanstd, p0),
        dT3lo=pct(dT3, 10), dTd3lo=pct(dTd3, 10), dTd3hi=pct(dTd3, 90),
        t=med(t), td=med(td), gust=pct(A[:, VI["fx"]], 90),
        r=_nanagg(np.nanmean, r),
        rfrac=_nanagg(np.nanmean, np.where(np.isnan(r), np.nan, r > 0.1)),
        veer=med(veer), u=med(uw), v=med(vw),
    )


def day_index(n):
    """Óra sorszáma (00 UTC-től) -> helyi (UTC+1) nap sorszáma."""
    return (np.arange(n) + 1) // 24


DAILY_AGG = [
    ("p0_mean", "p0", np.nanmean), ("p0_min", "p0", np.nanmin),
    ("dp3_min", "dp3", np.nanmin), ("dp3_max", "dp3", np.nanmax),
    ("adp3_max", "adp3", np.nanmax), ("adp3_mean", "adp3", np.nanmean),
    ("trough_max", "trough", np.nanmax), ("trough_sum", "trough", np.nansum),
    ("pstd_max", "pstd", np.nanmax), ("dT3_min", "dT3lo", np.nanmin),
    ("dTd3_min", "dTd3lo", np.nanmin), ("dTd3_max", "dTd3hi", np.nanmax),
    ("t_mean", "t", np.nanmean), ("td_mean", "td", np.nanmean),
    ("gust_max", "gust", np.nanmax), ("r_sum", "r", np.nansum),
    ("rfrac_max", "rfrac", np.nanmax), ("veer_max", "veer", np.nanmax),
    ("veer_min", "veer", np.nanmin), ("u_mean", "u", np.nanmean),
    ("v_mean", "v", np.nanmean),
]


def daily(H, n, min_hours=18):
    """Helyi napi aggregálás; a napnak legalább min_hours órányi adata kell."""
    di = day_index(n)
    nd = di.max() + 1
    F = {}
    for name, src, f in DAILY_AGG:
        x, out = H[src], np.full(nd, np.nan)
        for d in range(nd):
            s = x[di == d]
            if np.isfinite(s).sum() >= min_hours:
                out[d] = f(s)
        F[name] = out
    for k in ("p0", "t", "td"):
        x = F[k + "_mean"]
        F[k + "_d24"] = x - np.r_[np.nan, x[:-1]]
    F["absdp24"] = np.abs(F["p0_d24"])
    return F


def station_daily(A, n):
    """Állomásonkénti front-átvonulási jelek, napi országos összesítéssel."""
    p0, t, u, fx = A[:, VI["p0"]], A[:, VI["t"]], A[:, VI["u"]], A[:, VI["fx"]]
    td = dewpoint(t, u)
    di = day_index(n)
    nd = di.max() + 1
    S = A.shape[0]
    dT24, dTd24, dp24 = t - shift(t, 24), td - shift(td, 24), p0 - shift(p0, 24)
    keys = ["passfrac", "passrise", "tdrop24", "tdrise24", "tdfall24", "gustfrac", "pfall24", "prise24"]
    out = {k: np.full(nd, np.nan) for k in keys}
    starts = np.searchsorted(di, np.arange(nd))
    med = lambda x: _nanagg(np.nanmedian, x)
    for d in range(nd):
        a, b = starts[d], starts[d] + 24
        if a - 12 >= 0 and b + 12 <= n:
            # nyomásminimum (völgy) átvonulása: a ±12 órával bővített ablak
            # minimuma a napra esik, előtte és utána is >1 hPa a változás
            w = p0[:, a - 12:b + 12]
            ok = np.isfinite(w).sum(1) >= 40
            if ok.sum() >= 10:
                im = np.argmin(np.where(np.isfinite(w), w, np.inf), 1)
                inday = (im >= 12) & (im < 36)
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    rise = np.array([np.nanmax(w[s, im[s]:]) - w[s, im[s]] for s in range(S)])
                    fall = np.array([np.nanmax(w[s, :im[s] + 1]) - w[s, im[s]] for s in range(S)])
                out["passfrac"][d] = (inday & (rise > 1.0) & (fall > 1.0))[ok].mean()
                out["passrise"][d] = np.nanmedian(np.where(inday, rise, 0)[ok])
        if b > n:
            continue
        for name, x, f in (("tdrop24", dT24, np.nanmin), ("tdrise24", dT24, np.nanmax),
                           ("tdfall24", dTd24, np.nanmin), ("pfall24", dp24, np.nanmin),
                           ("prise24", dp24, np.nanmax)):
            m = med(x[:, a:b])
            if np.isfinite(m).sum() >= 18:
                out[name][d] = f(m)
        g = fx[:, a:b]
        okg = np.isfinite(g).sum(1) >= 18
        if okg.sum() >= 10:
            out["gustfrac"][d] = (np.nanmax(np.where(np.isfinite(g), g, -1), 1)[okg] >= 12).mean()
    return out


def features(A):
    """Napi jellemző-szótár egy [állomás, VARS, óra] tömbből (első óra 00 UTC)."""
    n = A.shape[2]
    F = daily(hourly(A), n)
    F.update(station_daily(A, n))
    return F


# ---------------------------------------------------------------- előrejelzés

def predict(F, model=None):
    """Napi valószínűségek a front_model.json együtthatóival (csak numpy).

    Visszaad: p_front [nap], p_type [nap, 4] (nincs, meleg, hideg, kettős).
    A hiányzó jellemzőt a tanítóhalmaz átlagával pótolja, mint a tanításkor.
    """
    if model is None:
        model = json.loads(MODEL_JSON.read_text())
    keys = model["features"]
    X = np.array([F[k] for k in keys], dtype=float).T
    fill = np.array(model["impute"])
    X = np.where(np.isfinite(X), X, fill)
    Z = (X - np.array(model["mean"])) / np.array(model["scale"])
    zb = Z @ np.array(model["binary"]["coef"]) + model["binary"]["intercept"]
    p_front = 1 / (1 + np.exp(-zb))
    zt = Z @ np.array(model["type"]["coef"]).T + np.array(model["type"]["intercept"])
    zt -= zt.max(1, keepdims=True)
    p_type = np.exp(zt) / np.exp(zt).sum(1, keepdims=True)
    return p_front, p_type


# ---------------------------------------------------------------- historikus adat

def _get(url, timeout=300):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch(hist, stations=P0_STATIONS):
    """A historikus órás állomási fájlokból a HIST_START utáni sorok mentése."""
    hist = pathlib.Path(hist).expanduser()
    hist.mkdir(parents=True, exist_ok=True)
    index = _get(HIST_URL, 60).decode("latin-1")
    files = sorted(set(re.findall(r"HABP_1H_(\d+)_(\d+)_(\d+)_hist\.zip", index)))
    since = HIST_START.strftime("%Y%m%d%H%M")

    def job(st):
        dst = hist / f"{st}.csv"
        if dst.exists():
            return st, "megvan"
        names = [f"HABP_1H_{a}_{b}_{c}_hist.zip" for a, b, c in files if a == st and c >= since[:8]]
        rows = []
        for name in names:
            z = zipfile.ZipFile(io.BytesIO(_get(HIST_URL + name)))
            lines = z.read(z.namelist()[0]).decode("utf-8", "replace").splitlines()
            hi = next(i for i, l in enumerate(lines) if l.startswith("StationNumber"))
            head = [x.strip() for x in lines[hi].split(";")]
            ix, ti = [head.index(k) for k in VARS], head.index("Time")
            for l in lines[hi + 1:]:
                c = l.split(";")
                if len(c) >= len(head) and c[ti].strip() >= since:
                    rows.append(";".join([c[ti].strip()] + [c[i].strip() for i in ix]))
        rows.sort()
        dst.write_text("time;" + ";".join(VARS) + "\n" + "\n".join(rows) + "\n")
        return st, len(rows)

    with cf.ThreadPoolExecutor(4) as ex:
        for st, res in ex.map(job, stations):
            print(st, res, flush=True)


def load_hist(hist):
    """[állomás, VARS, óra] tömb HIST_START-tól HIST_END-ig (npz gyorsítótárral)."""
    hist = pathlib.Path(hist).expanduser()
    cache = hist / "hist.npz"
    if cache.exists():
        return np.load(cache)["A"]
    files = sorted(hist.glob("*.csv"))
    n = int((HIST_END - HIST_START).total_seconds() // 3600)
    A = np.full((len(files), len(VARS), n), np.nan, np.float32)
    for si, f in enumerate(files):
        for l in f.read_text().splitlines()[1:]:
            c = l.split(";")
            i = int((dt.datetime.strptime(c[0], "%Y%m%d%H%M") - HIST_START).total_seconds() // 3600)
            if 0 <= i < n:
                for vi, v in enumerate(c[1:]):
                    if v and v != "-999":
                        try:
                            A[si, vi, i] = float(v)
                        except ValueError:
                            pass
    np.savez(cache, A=A)
    return A


def read_frontcode(path):
    with open(path, newline="") as f:
        return {r["date"]: int(r["frontcode"]) for r in csv.DictReader(f, delimiter=";")}


# ---------------------------------------------------------------- tanítás

def fit(hist, frontcode_path, out=MODEL_JSON, C=0.1):
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import (accuracy_score, balanced_accuracy_score,
                                 brier_score_loss, confusion_matrix, roc_auc_score)
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    # sklearn 1.10+: a C helyett alpha=1/C az új név; a régebbi változatok
    # csak C-t ismernek, ezért maradunk a C-nél, és elnémítjuk a figyelmeztetést.
    warnings.filterwarnings("ignore", category=FutureWarning, module="sklearn")
    F = features(load_hist(hist))
    keys = sorted(F)
    nd = len(F[keys[0]])
    dates = [HIST_START.date() + dt.timedelta(days=i) for i in range(nd)]
    fc = read_frontcode(frontcode_path)
    # az utolsó (2026-01-01) helyi nap csak egy órát tartalmaz, kimarad
    y = np.array([fc.get(d.isoformat(), -1) if d < HIST_END.date() else -1 for d in dates])
    yr = np.array([d.year for d in dates])
    X = np.array([F[k] for k in keys]).T
    yb = y > 1
    g = np.array([GROUP.get(v, -1) for v in y])
    pipe = lambda: make_pipeline(SimpleImputer(), StandardScaler(), LogisticRegression(C=C, max_iter=5000))

    years, cm = [], np.zeros((4, 4), int)
    print("év   napok  front%  AUC    talált  Brier  | perzisztencia  | 4 csoport  kiegyens.")
    for test in (2023, 2024, 2025):
        tr, te = (y > 0) & (yr != test), (y > 0) & (yr == test)
        p = pipe().fit(X[tr], yb[tr]).predict_proba(X[te])[:, 1]
        pg = pipe().fit(X[tr], g[tr]).predict(X[te])
        pers = (np.roll(y, 1) > 1)[te]
        r = dict(year=test, days=int(te.sum()), base=float(yb[te].mean()),
                 auc=roc_auc_score(yb[te], p), acc=accuracy_score(yb[te], p > 0.5),
                 brier=brier_score_loss(yb[te], p), persistence=accuracy_score(yb[te], pers),
                 type_acc=accuracy_score(g[te], pg), type_bal=balanced_accuracy_score(g[te], pg))
        cm += confusion_matrix(g[te], pg, labels=[0, 1, 2, 3])
        years.append(r)
        print(f"{test} {r['days']:5d}  {r['base']:5.1%}  {r['auc']:.3f}  {r['acc']:5.1%}  {r['brier']:.3f}"
              f"  | {r['persistence']:5.1%}         | {r['type_acc']:5.1%}     {r['type_bal']:5.1%}")
    mean = {k: float(np.mean([r[k] for r in years])) for k in years[0] if k not in ("year", "days")}
    print(f"átlag        {mean['base']:5.1%}  {mean['auc']:.3f}  {mean['acc']:5.1%}  {mean['brier']:.3f}"
          f"  | {mean['persistence']:5.1%}         | {mean['type_acc']:5.1%}     {mean['type_bal']:5.1%}")
    print("típus-tévesztési mátrix (sor: HungaroMet, oszlop: modell; nincs/meleg/hideg/kettős):")
    print(cm)

    m = y > 0
    mb, mt = pipe().fit(X[m], yb[m]), pipe().fit(X[m], g[m])
    imp, sc = mb[0], mb[1]
    assert np.allclose(imp.statistics_, mt[0].statistics_)
    model = {
        "about": "holazeso front-jelző: napi logisztikus regresszió a HungaroMet "
                 "frontcode-ra tanítva (tools/front_model.py fit)",
        "trained": f"{dates[np.where(m)[0][0]]}..{dates[np.where(m)[0][-1]]}",
        "stations": len(P0_STATIONS), "C": C, "features": keys,
        "impute": imp.statistics_.round(5).tolist(),
        "mean": sc.mean_.round(5).tolist(), "scale": sc.scale_.round(5).tolist(),
        "binary": {"coef": mb[2].coef_[0].round(5).tolist(), "intercept": round(float(mb[2].intercept_[0]), 5)},
        "type": {"classes": GROUP_NAMES, "coef": mt[2].coef_.round(5).tolist(),
                 "intercept": mt[2].intercept_.round(5).tolist()},
        "backtest": {"years": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in r.items()} for r in years],
                     "mean": {k: round(v, 4) for k, v in mean.items()}, "type_confusion": cm.tolist()},
    }
    # önellenőrzés: a numpy-s predict ugyanazt adja, mint a sklearn
    pf, pt = predict(F, model)
    assert np.allclose(pf[m], mb.predict_proba(X[m])[:, 1], atol=1e-3)
    assert np.allclose(pt[m], mt.predict_proba(X[m]), atol=1e-3)
    pathlib.Path(out).write_text(json.dumps(model, ensure_ascii=False, indent=1) + "\n")
    print("modell:", out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("fetch", help="historikus órás állomási adatok letöltése")
    a.add_argument("--hist", required=True)
    a = sub.add_parser("fit", help="visszateszt és tanítás (scikit-learn kell)")
    a.add_argument("--hist", required=True)
    a.add_argument("--frontcode", required=True, help="frontcode.csv (a front-data ágról)")
    a.add_argument("--out", default=str(MODEL_JSON))
    args = ap.parse_args(argv)
    if args.cmd == "fetch":
        fetch(args.hist)
    else:
        fit(args.hist, args.frontcode, args.out)


if __name__ == "__main__":
    sys.exit(main())
