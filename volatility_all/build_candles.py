#!/usr/bin/env python3
"""Шаг 1. Кэш свечей (Свечи_2016/_cache/*.csv.gz) -> data/candles/<ТИКЕР>.parquet.

Единый датасет свечей из методики (data/candles_1min.parquet), только разбитый по
бумагам: 150 млн строк одной таблицей в 16 ГБ памяти не помещаются. Читается как
одна таблица: pd.read_parquet('data/candles') — колонка T появится из имён файлов не
сама, поэтому T записана внутри каждого файла.

Заодно пишет data/market_activity.parquet: сколько бумаг торговалось в начале
(10:00–10:19) и в конце (18:20–18:39) основной сессии каждого дня и оборот в рублях —
по нему выбираются полные торговые дни (см. compute_volatility.full_days).

    python build_candles.py            # пересобирает только бумаги, у которых обновился кэш
"""
from __future__ import annotations

import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
import moex_2016_parser as P  # noqa: E402  — список бумаг и склейка тикеров

CACHE = ROOT / "Свечи_2016" / "_cache"
OUT = HERE / "data" / "candles"


def build_one(args):
    T, parts, out = args
    if out.exists() and out.stat().st_mtime >= max(p.stat().st_mtime for p in parts):
        d = pd.read_parquet(out, columns=["begin", "VALUE"])
    else:
        frames = []
        for p in parts:
            x = pd.read_csv(p)
            if x.empty:  # год, когда бумага числилась, но сделок на TQBR не было: в файле только заголовок
                continue
            x["begin"] = pd.to_datetime(x["begin"])
            x["end"] = pd.to_datetime(x["end"])
            x["SECID"] = p.name.rsplit("_", 1)[0]
            frames.append(x)
        if not frames:
            return T, 0, pd.DataFrame(columns=["date", "early", "late", "value", "T"])
        d = pd.concat(frames, ignore_index=True)
        # старый тикер (YNDX, FIVE…) кончается там, где начинается новый; на стыке оставляем новый
        d["_new"] = d.SECID == T
        d = d.sort_values(["begin", "_new"]).drop_duplicates("begin", keep="last").drop(columns="_new")
        d = d.rename(columns={"open": "OPEN", "high": "HIGH", "low": "LOW", "close": "CLOSE",
                              "volume": "VOLUME", "value": "VALUE"})
        d.insert(0, "T", T)
        d = d.reset_index(drop=True)
        d.to_parquet(out, index=False)
    m = d.begin.dt.hour * 60 + d.begin.dt.minute
    date = d.begin.dt.normalize()
    act = pd.DataFrame({
        "date": date,
        "early": (m >= 600) & (m < 620),
        "late": (m >= 1100) & (m < 1120),
        "value": d["VALUE"].values,
    }).groupby("date")[["early", "late", "value"]].sum()
    act["T"] = T
    return T, len(d), act.reset_index()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    session = P.make_session()
    tickers, names = P.universe(session, "all")
    tasks = []
    for T in tickers:
        secids = [T] + ([P.PREDECESSORS[T]] if T in P.PREDECESSORS else [])
        parts = sorted(p for s in secids for p in CACHE.glob(f"{s}_*.csv.gz")
                       if p.name.rsplit("_", 1)[0] == s)
        if parts:
            tasks.append((T, parts, OUT / f"{T}.parquet"))
        else:
            print(f"{T}: в кэше нет свечей", flush=True)
    acts, total = [], 0
    with ProcessPoolExecutor(max(1, (os.cpu_count() or 2) - 2)) as ex:
        for T, n, act in ex.map(build_one, tasks):
            total += n
            acts.append(act)
            print(f"{T}: {n:,} свечей".replace(",", " "), flush=True)
    act = pd.concat(acts, ignore_index=True)
    act.to_parquet(HERE / "data" / "market_activity.parquet", index=False)
    pd.Series(names, name="name").rename_axis("T").reset_index().to_csv(
        HERE / "data" / "tickers.csv", index=False, encoding="utf-8-sig")
    print(f"ГОТОВО: {len(tasks)} бумаг, {total:,} свечей -> {OUT}".replace(",", " "))


if __name__ == "__main__":
    main()
