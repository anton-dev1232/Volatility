#!/usr/bin/env python3
"""Шаг 4 (по желанию). Панель волатильности -> output/по_годам/volatility_<ГОД>.xlsx.

Общий volatility_panel.csv весит ~250 МБ, и Numbers на нём зависает. Файлы по годам
(30–60 тыс. строк) открываются где угодно. К колонкам панели добавлены name и
vol_year_pct = 100·√(252·rv_ss_total) — основная мера в % годовых.
"""
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
OUT = HERE / "output" / "по_годам"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    p = pd.read_parquet(HERE / "output" / "volatility_panel.parquet")
    names = pd.read_csv(HERE / "data" / "tickers.csv", encoding="utf-8-sig").set_index("T")["name"]
    p.insert(1, "name", p["T"].map(names))
    p.insert(5, "vol_year_pct", (100 * np.sqrt(252 * p.rv_ss_total)).round(2))
    p["flag"] = p["flag"].fillna("")
    for y, g in p.groupby(p.date.dt.year):
        path = OUT / f"volatility_{y}.xlsx"
        with pd.ExcelWriter(path, engine="xlsxwriter",
                            engine_kwargs={"options": {"nan_inf_to_errors": True}}) as w:
            g.to_excel(w, sheet_name="panel", index=False)
            ws = w.sheets["panel"]
            ws.freeze_panes(1, 2)
            ws.autofilter(0, 0, len(g), len(g.columns) - 1)
            ws.set_column(0, 0, 8)
            ws.set_column(1, 1, 28)
            ws.set_column(2, 2, 11, w.book.add_format({"num_format": "yyyy-mm-dd"}))
            ws.set_column(4, 4, 30)
        print(f"{path.name}: {len(g)} строк", flush=True)


if __name__ == "__main__":
    main()
