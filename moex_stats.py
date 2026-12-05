#!/usr/bin/env python3
"""Описательная статистика по минуткам топ-40 с 2016 года (кэш moex_2016_parser.py).

    python moex_stats.py   # -> Свечи_2016/Статистика/descriptive_stats.xlsx

Дневные цены берутся из основной сессии (будни 10:00–18:50 с аукционом закрытия):
утро, вечер и выходные тонкие и сдвигают «закрытие». Доходности скорректированы
на дивиденды; сплиты ISS уже учла в истории сама.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import moex_2016_parser as m

OUT = m.OUTDIR
CACHE = OUT / "_cache"
DIV_CSV = OUT / "Дивиденды" / "dividends_2016.csv"
STAT_DIR = OUT / "Статистика"

MAIN_OPEN, MAIN_CLOSE = 10 * 60, 18 * 60 + 50   # окно основной сессии, минуты от полуночи
RV_END = 18 * 60 + 40                            # сетка RV — до начала аукциона закрытия
BIN = 5                                          # минут в баре для реализованной волатильности
MAX_GAP_DAYS = 10                                # доходность через долгую остановку торгов — не в распределение
T1_SWITCH = date(2023, 7, 31)                    # переход MOEX с T+2 на T+1
ANN = 252

# Пересчёт старого тикера в единицы нового: 5 GDR Ленты = 1 акция LENT.
UNIT = {"LNTA": 5.0}
# Битая свеча ISS: у 11 бумаг CLOSE ниже LOW (технический сбой биржи).
BAD_MINUTES = {pd.Timestamp("2017-12-01 12:04:00")}


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def load_minutes(base: str) -> pd.DataFrame:
    secids = ([m.PREDECESSORS[base]] if base in m.PREDECESSORS else []) + [base]
    parts = []
    for s in secids:
        for p in sorted(CACHE.glob(f"{s}_*.csv.gz")):
            d = pd.read_csv(p, usecols=["begin", "open", "high", "low", "close", "volume", "value"], parse_dates=["begin"])
            k = UNIT.get(s, 1.0)
            if k != 1.0:
                d[["open", "high", "low", "close"]] *= k
                d["volume"] /= k
            d["secid"] = s
            parts.append(d)
    df = pd.concat(parts, ignore_index=True).sort_values("begin").drop_duplicates("begin")
    return df[~df["begin"].isin(BAD_MINUTES)].reset_index(drop=True)


def load_dividends() -> dict[str, list[tuple[date, date, float]]]:
    """тикер ао -> [(T-1 или None, дата отсечки, дивиденд)] — только обыкновенные акции, без отменённых."""
    dv = pd.read_csv(DIV_CSV, sep=";", encoding="utf-8-sig", dtype=str)
    out: dict[str, list] = {}
    for r in dv.itertuples():
        if r.ticker not in (r.issuer, m.PREDECESSORS.get(r.issuer)) or not isinstance(r.dividend, str) or r.status == "отменён":
            continue
        t1 = date.fromisoformat(r.t1) if isinstance(r.t1, str) and r.t1 else None
        out.setdefault(r.issuer, []).append((t1, date.fromisoformat(r.registry), float(r.dividend)))
    return out


def ex_dates(divs: list, days: pd.DatetimeIndex) -> pd.Series:
    """Дивиденд на дату экс-дивиденда (первый торговый день после T-1)."""
    td = np.array(days.date)
    s = pd.Series(0.0, index=days)
    for t1, reg, d in divs:
        if t1 is None:
            # T-1 нет (dohod.ru): последний день покупки = отсечка минус лаг расчётов в торговых днях
            lag = 1 if reg >= T1_SWITCH else 2
            i = np.searchsorted(td, reg, side="right") - 1 - lag
            if i < 0:
                continue
            t1 = td[i]
        j = np.searchsorted(td, t1, side="right")
        if j < len(td):
            s.iloc[j] += d
    return s


def max_drawdown(idx: pd.Series) -> tuple[float, object]:
    dd = idx / idx.cummax() - 1
    return float(dd.min()), dd.idxmin()


def per_ticker(base: str, divs: list) -> tuple[dict, pd.DataFrame, pd.Series]:
    df = load_minutes(base)
    t = df["begin"]
    mins = t.dt.hour * 60 + t.dt.minute
    wk = t.dt.day_of_week < 5
    main = df[wk & (mins >= MAIN_OPEN) & (mins < MAIN_CLOSE)].copy()
    main["d"] = main["begin"].dt.normalize()

    g = main.groupby("d")
    day = pd.DataFrame({
        "open": g["open"].first(), "close": g["close"].last(),
        "high": g["high"].max(), "low": g["low"].min(),
        "value": g["value"].sum(), "candles": g.size(),
    })
    # оборот и свечи — по всем сессиям дня, включая утро/вечер
    allday = df.groupby(df["begin"].dt.normalize()).agg(value_all=("value", "sum"), candles_all=("value", "size"))
    day = day.join(allday, how="left")

    div = ex_dates(divs, day.index)
    prev = day["close"].shift(1)
    gap_days = day.index.to_series().diff().dt.days
    day["div"] = div
    day["r"] = np.log((day["close"] + div) / prev)               # close-to-close, с дивидендом
    day["r_price"] = np.log(day["close"] / prev)
    day["r_night"] = np.log((day["open"] + div) / prev)          # закрытие -> открытие
    day["r_intra"] = np.log(day["close"] / day["open"])          # открытие -> закрытие
    day["long_gap"] = gap_days > MAX_GAP_DAYS

    # реализованная волатильность: регулярная 5-минутная сетка, цена forward-fill внутри дня
    rv = main[(main["begin"].dt.hour * 60 + main["begin"].dt.minute) < RV_END]
    b = (rv["begin"].dt.hour * 60 + rv["begin"].dt.minute - MAIN_OPEN) // BIN
    grid = rv.assign(b=b).pivot_table(index="d", columns="b", values="close", aggfunc="last")
    first_open = rv.groupby("d")["open"].first()
    grid.insert(0, -1, first_open)
    lr = np.log(grid.ffill(axis=1)).diff(axis=1)
    day["rv"] = (lr ** 2).sum(axis=1, min_count=1)
    day["bins_traded"] = grid.drop(columns=-1).notna().sum(axis=1)
    nbins = (RV_END - MAIN_OPEN) // BIN

    tr_idx = np.exp(day["r"].fillna(0).cumsum())
    pr_idx = day["close"] / day["close"].iloc[0]
    day["tr_idx"] = tr_idx

    ok = day["r"].notna() & ~day["long_gap"]
    r = day.loc[ok, "r"]
    years = (day.index[-1] - day.index[0]).days / 365.25
    mdd, mdd_at = max_drawdown(tr_idx)
    imax, imin = r.idxmax(), r.idxmin()
    sd = r.std()
    last12 = day[day.index > day.index[-1] - pd.Timedelta(days=365)]

    s = {
        "Тикер": base,
        "SECID": ", ".join(df["secid"].unique()),
        "Первый день": day.index[0].date(),
        "Последний день": day.index[-1].date(),
        "Лет истории": round(years, 2),
        "Торговых дней": len(day),
        "Минутных свечей": len(df),
        "Свечей в день (осн. сессия)": day["candles"].mean(),
        "Доля минут осн. сессии со сделками, %": day["candles"].sum() / (len(day) * (MAIN_CLOSE - MAIN_OPEN)) * 100,
        "Медианный оборот в день, млн ₽": day["value_all"].median() / 1e6,
        "Медианный оборот за 12 мес., млн ₽": last12["value_all"].median() / 1e6,
        "Оборот всего, млрд ₽": df["value"].sum() / 1e9,
        "Цена первая, ₽": day["close"].iloc[0],
        "Цена последняя, ₽": day["close"].iloc[-1],
        "Цена мин, ₽": day["low"].min(),
        "Цена макс, ₽": day["high"].max(),
        "Ценовая доходность, %": (pr_idx.iloc[-1] - 1) * 100,
        "Полная доходность с дивидендами, %": (tr_idx.iloc[-1] - 1) * 100,
        "CAGR полной доходности, %": (tr_idx.iloc[-1] ** (1 / years) - 1) * 100 if years > 0.5 else np.nan,
        "Дивидендов выплачено": int((day["div"] > 0).sum()),
        "Дивидендов всего, ₽": day["div"].sum(),
        "Дневных доходностей": len(r),
        "Средняя дневная доходность, %": r.mean() * 100,
        "Ст. откл. дневной доходности, %": sd * 100,
        "Волатильность годовая (дневные), %": sd * np.sqrt(ANN) * 100,
        "Волатильность годовая RV 5 мин, %": np.sqrt(day.loc[ok, "rv"].mean() * ANN) * 100,
        "Медианная дневная RV (годовая), %": np.sqrt(day.loc[ok, "rv"].median() * ANN) * 100,
        "Волатильность ночная (закр.→откр.), %": day.loc[ok, "r_night"].std() * np.sqrt(ANN) * 100,
        "Волатильность дневная (откр.→закр.), %": day.loc[ok, "r_intra"].std() * np.sqrt(ANN) * 100,
        "Доля ночной дисперсии, %": day.loc[ok, "r_night"].var() / r.var() * 100,
        "Асимметрия": r.skew(),
        "Эксцесс": r.kurt(),
        "Доля дней |r| > 3σ, %": (r.abs() > 3 * sd).mean() * 100,
        "Худший день, %": (np.exp(r.min()) - 1) * 100,
        "Дата худшего дня": imin.date(),
        "Лучший день, %": (np.exp(r.max()) - 1) * 100,
        "Дата лучшего дня": imax.date(),
        "Макс. просадка, %": mdd * 100,
        "Дно просадки": mdd_at.date(),
        "Доля 5-мин баров со сделками, %": day["bins_traded"].mean() / nbins * 100,
        "Исключено доходностей через паузу > 10 дн.": int(day["long_gap"].sum()),
    }

    yr = []
    for y, d in day.groupby(day.index.year):
        okk = d["r"].notna() & ~d["long_gap"]
        rr = d.loc[okk, "r"]
        mdd_y, _ = max_drawdown(d["tr_idx"])
        start = day["tr_idx"][day.index < d.index[0]]
        base_idx = start.iloc[-1] if len(start) else d["tr_idx"].iloc[0] / np.exp(d["r"].fillna(0).iloc[0])
        yr.append({
            "Тикер": base, "Год": y, "Торговых дней": len(d),
            "Минутных свечей": int(d["candles_all"].sum()),
            "Медианный оборот в день, млн ₽": d["value_all"].median() / 1e6,
            "Цена на конец, ₽": d["close"].iloc[-1],
            "Полная доходность, %": (d["tr_idx"].iloc[-1] / base_idx - 1) * 100,
            "Волатильность (дневные), %": rr.std() * np.sqrt(ANN) * 100 if len(rr) > 20 else np.nan,
            "Волатильность RV 5 мин, %": np.sqrt(d.loc[okk, "rv"].mean() * ANN) * 100 if len(rr) > 20 else np.nan,
            "Асимметрия": rr.skew() if len(rr) > 20 else np.nan,
            "Эксцесс": rr.kurt() if len(rr) > 20 else np.nan,
            "Худший день, %": (np.exp(rr.min()) - 1) * 100 if len(rr) else np.nan,
            "Лучший день, %": (np.exp(rr.max()) - 1) * 100 if len(rr) else np.nan,
            "Макс. просадка в году, %": mdd_y * 100,
            "Дивидендов, ₽": d["div"].sum(),
        })
    return s, pd.DataFrame(yr), day["r"].where(~day["long_gap"])


def write_xlsx(path: Path, summary: pd.DataFrame, by_year: pd.DataFrame, rets: pd.DataFrame) -> None:
    import xlsxwriter

    wb = xlsxwriter.Workbook(str(path), {"nan_inf_to_errors": True})
    hf = wb.add_format({"bold": True, "bg_color": "#DCE6F1", "border": 1, "text_wrap": True, "valign": "vcenter"})
    f2 = wb.add_format({"num_format": "#,##0.00"})
    f0 = wb.add_format({"num_format": "#,##0"})
    fd = wb.add_format({"num_format": "yyyy-mm-dd"})
    fp = wb.add_format({"num_format": "0.00####"})

    def sheet(name, df, freeze_cols=1, widths=None):
        ws = wb.add_worksheet(name)
        ws.write_row(0, 0, list(df.columns), hf)
        for i, row in enumerate(df.itertuples(index=False), 1):
            for j, v in enumerate(row):
                col = df.columns[j]
                if v is None or (isinstance(v, float) and np.isnan(v)):
                    continue
                if isinstance(v, (date, pd.Timestamp)):
                    ws.write_datetime(i, j, datetime.combine(v, datetime.min.time()) if isinstance(v, date) and not isinstance(v, datetime) else v, fd)
                elif isinstance(v, str):
                    ws.write_string(i, j, v)
                elif "₽" in col and "Цена" in col:
                    ws.write_number(i, j, float(v), fp)
                elif isinstance(v, (int, np.integer)) or col in ("Год",):
                    ws.write_number(i, j, float(v), f0)
                else:
                    ws.write_number(i, j, float(v), f2)
        ws.set_row(0, 60)
        ws.freeze_panes(1, freeze_cols)
        ws.autofilter(0, 0, len(df), len(df.columns) - 1)
        ws.set_column(0, len(df.columns) - 1, widths or 12)
        return ws

    sheet("summary", summary)
    sheet("by_year", by_year, freeze_cols=2)

    for title, col in (("vol_by_year", "Волатильность (дневные), %"), ("rv_by_year", "Волатильность RV 5 мин, %"),
                       ("return_by_year", "Полная доходность, %"), ("turnover_by_year", "Медианный оборот в день, млн ₽")):
        pv = by_year.pivot(index="Тикер", columns="Год", values=col).reindex(m.TOP40)
        pv.columns = [str(c) for c in pv.columns]
        ws = sheet(title, pv.reset_index())
        ws.conditional_format(1, 1, len(pv), len(pv.columns),
                              {"type": "3_color_scale", "min_color": "#63BE7B", "mid_color": "#FFFFFF", "max_color": "#F8696B"}
                              if title != "return_by_year" else
                              {"type": "3_color_scale", "min_color": "#F8696B", "mid_type": "num", "mid_value": 0,
                               "mid_color": "#FFFFFF", "max_color": "#63BE7B"})

    corr = rets.corr(min_periods=250).reindex(index=m.TOP40, columns=m.TOP40)
    ws = wb.add_worksheet("correlation")
    ws.write(0, 0, "Корреляция дневных доходностей (общие дни, ≥250)", hf)
    ws.write_row(0, 1, list(corr.columns), hf)
    for i, t in enumerate(corr.index, 1):
        ws.write(i, 0, t, hf)
        for j, v in enumerate(corr.loc[t].values, 1):
            if not np.isnan(v):
                ws.write_number(i, j, round(float(v), 3))
    ws.conditional_format(1, 1, len(corr), len(corr), {"type": "3_color_scale", "min_color": "#5A8AC6",
                                                         "mid_type": "num", "mid_value": 0, "mid_color": "#FFFFFF",
                                                         "max_color": "#F8696B"})
    ws.freeze_panes(1, 1)
    ws.set_column(0, 0, 14)
    ws.set_column(1, len(corr), 6.5)

    info = wb.add_worksheet("method")
    rows = [
        ("Данные", f"минутные свечи TQBR из {CACHE}, {summary['Минутных свечей'].sum():,} шт.".replace(",", " ")),
        ("Дневная цена", "основная сессия будних дней 10:00–18:50 (включая аукцион закрытия): open — первая сделка, close — последняя. Утро, вечер и выходные в дневную цену не идут, но идут в оборот и число свечей"),
        ("Доходность", "лог-доходность close-to-close с дивидендом: ln((C_t + D_t) / C_t−1), D_t — дивиденд в день экс-дивиденда (следующий торговый день после T-1)"),
        ("T-1 без данных", "если в файле дивидендов нет T-1 (строки dohod.ru): отсечка минус 2 торговых дня до 31.07.2023 (T+2) и минус 1 после (T+1)"),
        ("Годовая волатильность", f"ст. откл. дневных лог-доходностей × √{ANN}"),
        ("RV 5 мин", f"реализованная дисперсия дня: сумма квадратов {BIN}-минутных лог-доходностей на сетке 10:00–18:40 (цена forward-fill внутри дня, первая точка — open дня); годовая = √(среднее RV × {ANN}). У неликвидных бумаг (см. «Доля 5-мин баров со сделками») RV занижена: пустые бары дают нулевую доходность"),
        ("Ночная / дневная", "ночная — закрытие вчера → открытие сегодня (с дивидендом), дневная — открытие → закрытие; доля ночной дисперсии = var(ночная) / var(close-to-close)"),
        ("Паузы в торгах", f"доходности через паузу > {MAX_GAP_DAYS} календарных дней (X5 04.2024–01.2025, YDEX 06–07.2024, закрытие биржи 28.02–24.03.2022, OZON 10.2025) исключены из распределения, но входят в накопленную доходность"),
        ("Сплиты", "ISS отдаёт историю уже скорректированной на сплиты (GMKN 1:100, VTBR 5000:1 и др.)"),
        ("Склейка", "YDEX ← YNDX, X5 ← FIVE, ENPG ← ENPL (1:1); LENT ← LNTA: 5 GDR = 1 акция, цены LNTA × 5, объём ÷ 5"),
        ("Битые данные", "свеча 2017-12-01 12:04 исключена — у 11 бумаг CLOSE ниже LOW (сбой на стороне биржи)"),
        ("Асимметрия, эксцесс", "выборочные (pandas skew / kurt), эксцесс — избыточный, 0 у нормального распределения"),
        ("Просадка", "по индексу полной доходности, от предыдущего максимума"),
        ("Корреляция", "попарно по общим торговым дням, нужно ≥ 250 общих дней"),
        ("Сформировано", f"{datetime.now():%Y-%m-%d %H:%M:%S}"),
    ]
    for i, (k, v) in enumerate(rows):
        info.write(i, 0, k, hf)
        info.write(i, 1, v)
    info.set_column(0, 0, 22)
    info.set_column(1, 1, 140)
    wb.close()


def main() -> int:
    STAT_DIR.mkdir(parents=True, exist_ok=True)
    divs = load_dividends()
    summ, years, rets = [], [], {}
    for n, base in enumerate(m.TOP40, 1):
        s, y, r = per_ticker(base, divs.get(base, []))
        summ.append(s)
        years.append(y)
        rets[base] = r
        log(f"({n}/{len(m.TOP40)}) {base}: vol {s['Волатильность годовая (дневные), %']:.1f}%, "
            f"RV {s['Волатильность годовая RV 5 мин, %']:.1f}%, полная доходность {s['Полная доходность с дивидендами, %']:.0f}%")
    summary = pd.DataFrame(summ)
    by_year = pd.concat(years, ignore_index=True)
    rets = pd.DataFrame(rets)
    path = STAT_DIR / "descriptive_stats.xlsx"
    write_xlsx(path, summary, by_year, rets)
    summary.to_csv(STAT_DIR / "summary.csv", index=False, sep=";", encoding="utf-8-sig")
    by_year.to_csv(STAT_DIR / "by_year.csv", index=False, sep=";", encoding="utf-8-sig")
    log(f"ГОТОВО -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
