#!/usr/bin/env python3
"""Шаг 3. Signature plots по всем бумагам (по output/signature_values.csv и steps_by_ticker_year.csv).

output/signature_plots/
    signature_overview.pdf      — все бумаги, по 40 на страницу (как ячейка 5 ноутбука):
                                  RV / TSRV / RK за всю историю + бледные линии RV по годам
    signature_overview_pN.png   — те же страницы картинками
    signature_by_year.pdf       — по странице на бумагу: 11 панелей, по году на панель
"""
from __future__ import annotations

import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.backends.backend_pdf import PdfPages  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = HERE / "output"
PLOTS = OUT / "signature_plots"
TOL, PLATEAU = 0.10, 30
COL = {"RV": "#2a78d6", "TSRV": "#1baf7a", "RK": "#eb6834"}
YLIM = (0.6, 2.2)
XT = [1, 5, 15, 30, 60]


def style(ax):
    ax.axhspan(1 - TOL, 1 + TOL, color="#e8f0fa", zorder=0)
    ax.axhline(1, color="#9a9a92", lw=0.8, ls="--")
    ax.set_xscale("log"); ax.set_xticks(XT); ax.set_xticklabels(XT); ax.minorticks_off()
    ax.set_ylim(*YLIM)
    for s in ["top", "right"]:
        ax.spines[s].set_visible(False)


def curves(ax, x, lw=1.6, ms=3):
    for col in ["RV", "TSRV", "RK"]:
        y = x.set_index("k")[f"{col} / RV(30)"].dropna()
        ax.plot(y.index, np.clip(y.values, *YLIM), color=COL[col], lw=lw, marker="o", ms=ms, mec="white", zorder=3)


def legend(fig, y=0.985, years=True):
    h = [Line2D([0], [0], color=COL[c], lw=2, marker="o", ms=4) for c in COL]
    lab = ["RV", "TSRV", "Realized kernel"]
    if years:
        h.append(Line2D([0], [0], color="#2a78d6", lw=1, alpha=0.25))
        lab.append("RV по отдельным годам")
    fig.legend(h, lab, loc="upper left", bbox_to_anchor=(0.005, y), ncol=4, frameon=False, fontsize=10)


def main():
    PLOTS.mkdir(parents=True, exist_ok=True)
    sig = pd.read_csv(OUT / "signature_values.csv", encoding="utf-8-sig")
    st = pd.read_csv(OUT / "steps_by_ticker_year.csv", encoding="utf-8-sig")
    st["flag"] = st["flag"].fillna("")
    allh = st[st.year == "все"].set_index("T")
    order = allh.sort_values(["группа", "шаг", "RV 5/30"]).index.tolist()
    sig_all = sig[sig.year == "все"]
    sig_y = sig[sig.year != "все"]

    # ── обзор: 40 бумаг на страницу ──
    per = 40
    pages = [order[i:i + per] for i in range(0, len(order), per)]
    with PdfPages(PLOTS / "signature_overview.pdf") as pdf:
        for pn, names in enumerate(pages, 1):
            fig, axes = plt.subplots(8, 5, figsize=(16, 22), dpi=90, sharex=True, sharey=True)
            for ax, T in zip(axes.flat, names):
                style(ax)
                for _, yy in sig_y[sig_y["T"] == T].groupby("year"):
                    r = yy.set_index("k")["RV / RV(30)"]
                    ax.plot(r.index, np.clip(r.values, *YLIM), color="#2a78d6", lw=0.8, alpha=0.22, zorder=2)
                curves(ax, sig_all[sig_all["T"] == T])
                a = allh.loc[T]
                ax.axvline(a["шаг"], color=COL["RV"], lw=0.8, alpha=0.5)
                mark = " ⚠" if a["flag"] else ""
                ax.set_title(f"{T} · шаг {a['шаг']} · гр. {a['группа']} · {a['дней']} дн.{mark}", fontsize=9, loc="left")
            for ax in list(axes.flat)[len(names):]:
                ax.axis("off")
            legend(fig)
            fig.suptitle(f"Signature plots, вся история 2016–2026 · окно 10:00–18:40 · без 2% самых бурных дней · "
                         f"деление на RV(30) · полоса ±10% · ⚠ — есть флаг · стр. {pn}/{len(pages)}",
                         x=0.01, y=0.995, ha="left", fontsize=12)
            fig.tight_layout(rect=(0, 0, 1, 0.965))
            fig.savefig(PLOTS / f"signature_overview_p{pn}.png", facecolor="white")
            pdf.savefig(fig, facecolor="white")
            plt.close(fig)
            print(f"обзор: стр. {pn}/{len(pages)}", flush=True)

    # ── по годам: страница на бумагу ──
    names = pd.read_csv(HERE / "data" / "tickers.csv", encoding="utf-8-sig").set_index("T")["name"]
    years = [str(y) for y in range(2016, 2027)]
    with PdfPages(PLOTS / "signature_by_year.pdf") as pdf:
        for i, T in enumerate(order, 1):
            fig, axes = plt.subplots(3, 4, figsize=(16, 10), dpi=80, sharex=True, sharey=True)
            sy = st[st["T"] == T].set_index("year")
            for ax, y in zip(axes.flat, years + ["все"]):
                style(ax)
                x = sig[(sig["T"] == T) & (sig.year == y)]
                if y not in sy.index:
                    ax.text(0.5, 0.5, "нет полных дней", transform=ax.transAxes, ha="center", color="#9a9a92")
                    ax.set_title(y, fontsize=10, loc="left")
                    continue
                r = sy.loc[y]
                if x.empty:  # мало дней в году — шаг взят по всей истории
                    x = sig_all[sig_all["T"] == T]
                    curves(ax, x, lw=1, ms=2)
                    ax.text(0.97, 0.92, "кривая всей истории", transform=ax.transAxes, ha="right", fontsize=8, color="#9a9a92")
                else:
                    curves(ax, x)
                ax.axvline(r["шаг"], color=COL["RV"], lw=0.8, alpha=0.5)
                fl = r["flag"].replace("нет плато до 30 мин: RV-меры ненадёжны, брать yz21/rs", "нет плато")
                t = f"{'вся история' if y == 'все' else y} · шаг {r['шаг']} · гр. {r['группа']} · {r['дней']} дн."
                ax.set_title(t + (f"\n⚠ {fl}" if fl else ""), fontsize=9, loc="left",
                             color="#b0413e" if fl else "black")
            legend(fig, y=0.955, years=False)
            fig.suptitle(f"{T} — {names.get(T, '')}: signature plot по годам", x=0.01, y=0.995, ha="left", fontsize=13)
            fig.tight_layout(rect=(0, 0, 1, 0.93))
            pdf.savefig(fig, facecolor="white")
            plt.close(fig)
            if i % 25 == 0 or i == len(order):
                print(f"по годам: {i}/{len(order)}", flush=True)
    print(f"ГОТОВО -> {PLOTS}")


if __name__ == "__main__":
    sys.exit(main())
