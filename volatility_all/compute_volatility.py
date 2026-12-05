#!/usr/bin/env python3
"""Шаг 2. Меры волатильности по всем акциям TQBR с 2016 года — по методике
«методы_волатильности.md» (формулы в vol_lib.py — без изменений, копия из проекта).

Что пришлось адаптировать под 11 лет × 261 бумагу (в методике — 1 год × 40):

1. Полные дни. В методике: «была вечерняя сессия». Её до 2020 года не было, поэтому
   правило другое, с тем же смыслом: будний день, в который рынок отторговал всю
   основную сессию — в начале (10:00–10:19) и в конце (18:20–18:39) торговалось не меньше
   половины обычного для этого года числа бумаг, — и не праздничная сессия (с 2026 года
   биржа торгует в праздники в формате выходного дня: оборот 7–20% от обычного).
   Выходные выпадают, как и раньше. На периоде исходного проекта набор дней совпадает
   с «была вечерняя сессия», кроме субботы 01.11.2025 (рабочий день по переносу).
2. Шаг signature plot — по каждой бумаге И КАЖДОМУ ГОДУ отдельно: за 11 лет ликвидность
   бумаг меняется в разы (у SBER 2016 и 2026 разная микроструктура). Если в году у бумаги
   меньше MIN_YEAR_DAYS дней, берётся шаг по всей её истории.
3. Считается по одной бумаге за раз (в параллель), а не одной таблицей в памяти.
4. Ночная доходность в день сплита (список сплитов из ISS) обнуляется в NaN. На деле
   ISS уже пересчитал старые цены на сплит, а вокруг сплита торги стояли, так что это страховка.

    python compute_volatility.py              # всё
    python compute_volatility.py SBER GAZP    # только эти бумаги (для проверки)
"""
from __future__ import annotations

import os
import sys
import time
import warnings
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import vol_lib as V  # noqa: E402

warnings.filterwarnings("ignore")

DATA = HERE / "data"
OUT = HERE / "output"

# ── параметры методики (первая ячейка ноутбука) ──
STEPS = [1, 2, 3, 5, 10, 15, 20, 30, 45, 60]
CAND = [1, 2, 3, 5, 10, 15, 20, 30]
PLATEAU, TOL, TRIM = 30, 0.10, 0.02
GROUPS = [5, 15, 30]
MSRV_M = 23
YZ_N = 21
# ── добавлено для 11 лет ──
MIN_YEAR_DAYS = 60       # меньше дней в году — шаг берём по всей истории бумаги
FULL_DAY_SHARE = 0.5     # доля от обычного числа бумаг в начале и в конце сессии
HOLIDAY_VALUE_SHARE = 0.25  # оборот рынка ниже 25% от обычного — праздничная сессия «как в выходной»
RARE_CANDLES = 100       # медиана минутных свечей в окне за день меньше — «редкие сделки»
FEW_DAYS = 100           # всего дней меньше — «мало дней»


def full_days() -> pd.DatetimeIndex:
    a = pd.read_parquet(DATA / "market_activity.parquet")
    g = a.groupby("date").agg(early=("early", lambda s: (s > 0).sum()), late=("late", lambda s: (s > 0).sum()),
                              value=("value", "sum"))
    # оборот рынка относительно медианы ±20 торговых дней (по всем дням, включая выходные)
    val_ratio = g.value / g.value.rolling(41, center=True, min_periods=10).median()
    g = g[g.index.day_of_week < 5].assign(val_ratio=val_ratio)
    y = g.index.year
    ok = ((g.early >= FULL_DAY_SHARE * g.groupby(y).early.transform("median"))
          & (g.late >= FULL_DAY_SHARE * g.groupby(y).late.transform("median"))
          & (g.val_ratio >= HOLIDAY_VALUE_SHARE))
    return pd.DatetimeIndex(sorted(g.index[ok]))


def split_days() -> set[tuple[str, pd.Timestamp]]:
    """(тикер, дата) сплитов из ISS; без сети — пустое множество."""
    try:
        sys.path.insert(0, str(HERE.parent))
        import moex_2016_parser as P
        js = P.iss_get(P.make_session(), "statistics/engines/stock/splits.json", {}, tries=3)
        return {(r[1], pd.Timestamp(r[0])) for r in js["splits"]["data"]}
    except Exception as e:  # noqa: BLE001
        print(f"список сплитов не получен ({e}) — ночь в дни сплитов не обнуляется", flush=True)
        return set()


def pick_step(s: pd.Series) -> int:
    r = s / s.loc[PLATEAU]
    for k in CAND:
        if all(abs(r.loc[j] - 1) <= TOL for j in CAND if j >= k):
            return k
    return PLATEAU


def to_group(st: int) -> int:
    return next(g for g in GROUPS if st <= g)


def signature(d: dict, keep: np.ndarray) -> pd.DataFrame:
    """Точки signature plot по выбранным дням: средние RV, TSRV, RK на каждом шаге."""
    return pd.DataFrame({k: {"RV": d["rv_ss"][k][keep].mean(),
                             "TSRV": d["tsrv"][k][keep].mean() if k > 1 else np.nan,
                             "RK": d["rk"][k][keep].mean()} for k in STEPS}).T


def process(args):
    T, FD, splits = args
    t0 = time.time()
    g = pd.read_parquet(DATA / "candles" / f"{T}.parquet", columns=["begin", "HIGH", "LOW", "CLOSE"])
    g["date"] = g.begin.dt.normalize()
    g["minute"] = g.begin.dt.hour * 60 + g.begin.dt.minute
    g = g[g.date.isin(FD)]
    if g.empty:
        return T, None, None, None, "нет полных дней"
    P = V.price_matrix(g, FD)
    if len(P) < 2:
        return T, None, None, None, f"дней с ≥{V.MIN_CANDLES} свечами: {len(P)}"
    A = P.values
    dates = P.index
    years = dates.year.values

    # дневные ряды для signature plot — один раз на все дни, дальше режем по годам
    xi2 = V.noise_to_signal(A)
    daily = {"rv_ss": {k: V.rv_sub(A, k) for k in STEPS},
             "tsrv": {k: V.tsrv(A, k) for k in STEPS},
             "rk": {}}
    rk1, rkH = V.realized_kernel(A, 1, xi2)
    for k in STEPS:
        daily["rk"][k] = rk1 if k == 1 else V.realized_kernel(A, k, xi2)[0]

    def trimmed(mask):
        x = rk1[mask]
        q = np.quantile(x, 1 - TRIM)
        return mask & (rk1 <= q)

    sig_rows, step_rows = [], []
    all_mask = np.ones(len(dates), bool)
    sig_all = signature(daily, trimmed(all_mask))
    step_all = pick_step(sig_all.RV.loc[CAND])
    sig_rows.append(sig_all.assign(T=T, year="все"))
    n_cand_all = g[(g.minute >= V.WIN_START) & (g.minute < V.WIN_END)].groupby("date").size().reindex(dates)
    step_rows.append({"T": T, "year": "все", "дней": len(dates), "шаг": step_all, "группа": to_group(step_all),
                      "шаг из": "вся история", "свечей в день (медиана)": float(n_cand_all.median()),
                      **{f"RV {k}/30": sig_all.RV[k] / sig_all.RV[PLATEAU] for k in (1, 5, 15, 60)}})
    year_group = {}
    for y in sorted(set(years)):
        m = years == y
        nd = int(m.sum())
        if nd >= MIN_YEAR_DAYS:
            sig_y = signature(daily, trimmed(m))
            st = pick_step(sig_y.RV.loc[CAND])
            src = "свой год"
            sig_rows.append(sig_y.assign(T=T, year=str(y)))
        else:
            sig_y, st, src = sig_all, step_all, "вся история (мало дней в году)"
        year_group[y] = to_group(st)
        step_rows.append({"T": T, "year": str(y), "дней": nd, "шаг": st, "группа": year_group[y], "шаг из": src,
                          "свечей в день (медиана)": float(n_cand_all[m].median()),
                          **{f"RV {k}/30": sig_y.RV[k] / sig_y.RV[PLATEAU] for k in (1, 5, 15, 60)}})

    # ── панель: одна строка = бумага × день (ячейка 9 ноутбука) ──
    hl = V.high_low(g, dates)
    O = np.exp(A[:, 0]); C = np.exp(A[:, -1])
    H = np.maximum.reduce([hl.H.values, O, C]); L = np.minimum.reduce([hl.L.values, O, C])
    pos = FD.get_indexer(dates)
    prev_ok = np.r_[False, np.diff(pos) == 1]
    C_prev = np.r_[np.nan, C[:-1]]
    r_night = np.where(prev_ok, np.log(O / C_prev), np.nan)
    is_split = np.array([(T, dt) in splits for dt in dates])
    r_night[is_split] = np.nan

    k_day = np.array([year_group[y] for y in years])
    d = pd.DataFrame({"T": T, "date": dates, "step": k_day,
                      "n_candles": n_cand_all.values,
                      "open_1000": O, "close_1840": C, "high": H, "low": L, "r_night": r_night})
    # RV-меры с шагом группы своего года: считаем на каждой группе и берём нужную
    rv_plain = {k: V.rv_plain(A, k) for k in GROUPS}
    pick = lambda arrs: np.choose(np.searchsorted(GROUPS, k_day), [arrs[k] for k in GROUPS])
    d["rv"] = pick(rv_plain)
    d["rv_ss"] = pick({k: daily["rv_ss"][k] for k in GROUPS})
    d["tsrv"] = pick({k: daily["tsrv"][k] for k in GROUPS})
    d["msrv"] = V.msrv(A, MSRV_M)
    d["rk"], d["rk_H"] = rk1, rkH

    idx = dates
    o = pd.Series(r_night, index=idx); c = np.log(C / O)
    u = np.log(H / O); dd = np.log(L / O)
    d["rs"] = u * (u - c) + dd * (dd - c)
    d["yz21"] = V.yang_zhang(o, pd.Series(c, index=idx), pd.Series(u, index=idx), pd.Series(dd, index=idx), YZ_N).values

    sig = pd.concat(sig_rows).rename_axis("k").reset_index()
    steps = pd.DataFrame(step_rows)
    return T, d, sig, steps, f"{len(dates)} дней, {time.time() - t0:.0f} с"


def flags(steps: pd.DataFrame) -> pd.DataFrame:
    """Пометки по бумаге-году — аналог FLAG из ноутбука (там вручную для EVRZ и AKRN)."""
    f = []
    for _, r in steps.iterrows():
        x = []
        if r["шаг из"] == "свой год" and r["шаг"] == PLATEAU:
            x.append("нет плато до 30 мин: RV-меры ненадёжны, брать yz21/rs")
        if r["свечей в день (медиана)"] < RARE_CANDLES:
            x.append("редкие сделки")
        if r["year"] == "все" and r["дней"] < FEW_DAYS:
            x.append("мало дней")
        f.append("; ".join(x))
    return steps.assign(flag=f)


def main():
    t0 = time.time()
    OUT.mkdir(exist_ok=True)
    FD = full_days()
    splits = split_days()
    names = pd.read_csv(DATA / "tickers.csv", encoding="utf-8-sig").set_index("T")["name"]
    tickers = sys.argv[1:] or sorted(p.stem for p in (DATA / "candles").glob("*.parquet"))
    print(f"{len(tickers)} бумаг, {len(FD)} полных торговых дней, {FD.min().date()} — {FD.max().date()}", flush=True)

    panels, sigs, stepss, skipped = [], [], [], []
    with ProcessPoolExecutor(max(1, (os.cpu_count() or 2) - 2)) as ex:
        futs = {ex.submit(process, (T, FD, splits)): T for T in tickers}
        for i, fut in enumerate(as_completed(futs), 1):
            T, d, sig, steps, msg = fut.result()
            print(f"({i}/{len(tickers)}) {T}: {msg}", flush=True)
            if d is None:
                skipped.append(f"{T} ({msg})")
                continue
            panels.append(d); sigs.append(sig); stepss.append(steps)

    steps = flags(pd.concat(stepss, ignore_index=True))
    steps.insert(1, "name", steps["T"].map(names))
    fl = steps[steps.year != "все"].assign(year=lambda s: s.year.astype(int)).set_index(["T", "year"]).flag
    fl_all = steps[steps.year == "все"].set_index("T").flag

    panel = pd.concat(panels, ignore_index=True)
    # пометка строки: флаги её года + «мало дней» по бумаге
    key = list(zip(panel["T"], panel.date.dt.year))
    panel.insert(3, "flag", [
        "; ".join(x for x in dict.fromkeys((fl.get(k, "") + "; " + ("мало дней" if "мало дней" in fl_all.get(k[0], "") else "")).split("; ")) if x)
        for k in key])
    WIN = ["rv", "rv_ss", "tsrv", "msrv", "rk", "rs"]
    for m in WIN:
        panel[f"{m}_total"] = panel[m] + panel.r_night ** 2
    TOT = [f"{m}_total" for m in WIN] + ["yz21"]
    logs = [f"log_{m}" for m in TOT]
    for m in TOT:
        panel[f"log_{m}"] = np.log(panel[m].where(panel[m] > 0))
    cols = (["T", "date", "step", "flag", "n_candles", "open_1000", "close_1840", "high", "low", "r_night"]
            + WIN + ["rk_H"] + TOT[:-1] + ["yz21"] + logs)
    panel = panel[cols].sort_values(["T", "date"]).reset_index(drop=True)

    panel.to_parquet(OUT / "volatility_panel.parquet", index=False)
    panel.to_csv(OUT / "volatility_panel.csv", index=False, encoding="utf-8-sig")
    steps.round(4).to_csv(OUT / "steps_by_ticker_year.csv", index=False, encoding="utf-8-sig")

    sig = pd.concat(sigs, ignore_index=True)
    base = sig[sig.k == PLATEAU].set_index(["T", "year"]).RV
    for col in ["RV", "TSRV", "RK"]:
        sig[f"{col} / RV(30)"] = sig[col] / pd.Series(list(zip(sig["T"], sig.year))).map(base).values
    sig[["T", "year", "k", "RV", "TSRV", "RK", "RV / RV(30)", "TSRV / RV(30)", "RK / RV(30)"]].round(10).to_csv(
        OUT / "signature_values.csv", index=False, encoding="utf-8-sig")

    ann = lambda x: 100 * np.sqrt(252 * x)
    lvl = panel.groupby("T")[TOT].mean().apply(ann)
    lvl.insert(0, "name", lvl.index.map(names))
    lvl.insert(1, "группа (вся история)", steps[steps.year == "все"].set_index("T")["группа"])
    lvl.insert(2, "дней", panel.groupby("T").size())
    lvl.insert(3, "flag", fl_all)
    lvl.sort_values("rv_ss_total").round(2).to_csv(OUT / "mean_annual_vol_by_ticker.csv", encoding="utf-8-sig")
    lvl_y = panel.assign(year=panel.date.dt.year).groupby(["T", "year"])[TOT].mean().apply(ann)
    lvl_y.insert(0, "дней", panel.assign(year=panel.date.dt.year).groupby(["T", "year"]).size())
    lvl_y.round(2).to_csv(OUT / "mean_annual_vol_by_ticker_year.csv", encoding="utf-8-sig")

    print(f"панель: {panel.shape[0]:,} строк × {panel.shape[1]} колонок, {panel['T'].nunique()} бумаг".replace(",", " "))
    if skipped:
        print("пропущены: " + ", ".join(skipped))
    print(f"ГОТОВО за {(time.time() - t0) / 60:.1f} мин -> {OUT}")


if __name__ == "__main__":
    main()
