#!/usr/bin/env python3
"""Минутные свечи MOEX (TQBR) с 2016 года и дивиденды по всем акциям.

    python moex_2016_parser.py dividends                    # -> Свечи_2016/Дивиденды/ (все акции; --universe top40 — топ-40)
    python moex_2016_parser.py candles                      # все акции TQBR -> Свечи_2016/<ТИКЕР>/<ТИКЕР>_<ГОД>_1min.xlsx
    python moex_2016_parser.py candles --universe top40     # только прежний топ-40

Свечи качаются в gzip-csv кэш по (бумага, год); прерванный прогон продолжается
с места остановки. Год минуток ликвидной бумаги — до ~300 тыс. строк, десять лет
в один лист Excel (1 048 576 строк) не влезают, поэтому файл — на тикер и год.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import html
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path

import requests
import xlsxwriter

ISS = "https://iss.moex.com/iss"
BOARD = "TQBR"
PAGE = 500
START = datetime(2016, 1, 1)
OUTDIR = Path(__file__).resolve().parent / "Свечи_2016"
CA_BUNDLE = Path(__file__).resolve().parent / "certs" / "ca_bundle.pem"

# Топ-40 из выгрузки 27.09.2026 (тот же состав, что в doc/moex-dataset.html).
TOP40 = [
    "SBER", "ROSN", "LKOH", "NVTK", "SIBN", "GAZP", "GMKN", "TATN", "YDEX", "PLZL",
    "SNGS", "T", "VTBR", "PHOR", "AKRN", "OZON", "CHMF", "X5", "NLMK", "UNAC",
    "DOMRF", "PIKK", "RUAL", "MTSS", "MOEX", "CBOM", "VSMO", "IRAO", "MAGN", "IRKT",
    "SVCB", "LENT", "BANE", "EVRZ", "FLOT", "ENPG", "FESH", "HYDR", "MGNT", "UGLD",
]
# Бумага сменила тикер, а ISS не перенёс историю на новый: старые свечи берём
# под прежним кодом до первой свечи нового. T (бывш. TCSG) ISS уже склеил сам.
PREDECESSORS = {"YDEX": "YNDX", "X5": "FIVE", "LENT": "LNTA", "ENPG": "ENPL"}
# Привилегированные выпуски тех же эмитентов — нужны только для дивидендов.
PREFS = {"SBER": "SBERP", "TATN": "TATNP", "SNGS": "SNGSP", "BANE": "BANEP"}

COLS = ["begin", "end", "open", "high", "low", "close", "volume", "value"]
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130 Safari/537.36"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = "moex-2016-parser/1.0"
    # iss.moex.com перешёл на сертификат Минцифры (Russian Trusted Root CA),
    # которого нет в certifi: certs/ca_bundle.pem = certifi + этот корень.
    if CA_BUNDLE.exists():
        s.verify = str(CA_BUNDLE)
    return s


def iss_get(session: requests.Session, path: str, params: dict, tries: int = 20) -> dict:
    """GET к ISS с ретраями. Связь до ISS бывает рваной (подключение то 1 с, то
    висит), поэтому короткий connect-таймаут и много попыток с паузой до 30 с."""
    params = {"iss.meta": "off", **params}
    err = None
    for i in range(tries):
        try:
            r = session.get(f"{ISS}/{path}", params=params, timeout=(15, 60))
            if r.status_code == 200:
                return r.json()
            err = f"HTTP {r.status_code}: {r.text[:200]}"
        except (requests.RequestException, ValueError) as e:
            err = str(e)
        time.sleep(min(1.5 ** i, 30))
    raise RuntimeError(f"ISS не ответил ({path}): {err}")


def rows_to_dicts(block: dict) -> list[dict]:
    return [dict(zip(block["columns"], row)) for row in block["data"]]


def minute_borders(session: requests.Session, secid: str) -> tuple[datetime, datetime] | None:
    """Границы минутной истории бумаги на TQBR (None — минуток нет вовсе)."""
    js = iss_get(session, f"engines/stock/markets/shares/boards/{BOARD}/securities/{secid}/candleborders.json", {})
    for b in rows_to_dicts(js["borders"]):
        if b["interval"] == 1:
            return parse_dt(b["begin"]), parse_dt(b["end"])
    return None


def parse_dt(s: str) -> datetime:
    """'2025-09-25 06:59:00' -> datetime (быстрее strptime на миллионах строк)."""
    return datetime(int(s[0:4]), int(s[5:7]), int(s[8:10]), int(s[11:13]), int(s[14:16]), int(s[17:19]))


# ───────────────────────────── дивиденды ─────────────────────────────

def parse_num(s: str) -> float | None:
    s = s.replace("₽", "").replace("\xa0", "").replace(" ", "").replace(",", ".").rstrip("%")
    try:
        return float(s)
    except ValueError:
        return None


def parse_ru_date(s: str) -> date | None:
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", s.strip())
    return date(int(m[3]), int(m[2]), int(m[1])) if m else None


def html_tables(text: str, canceled: list | None = None) -> list[list[list[str]]]:
    """Таблицы страницы как списки ячеек. В `canceled` складываются строки с классом
    dividend_canceled — так smart-lab помечает отменённые выплаты (GAZP за 2021 год)."""
    tables = []
    for tb in re.findall(r"<table.*?</table>", text, re.S):
        rows = []
        for tr in re.findall(r"<tr.*?</tr>", tb, re.S):
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)
            rows.append([html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in cells])
            if canceled is not None and "dividend_canceled" in tr:
                canceled.append(rows[-1])
        tables.append(rows)
    return tables


def status(reg: date, canceled: bool = False) -> str:
    return "отменён" if canceled else ("объявлен" if reg > date.today() else "выплачен")


def fetch_page(session: requests.Session, url: str, tries: int = 4) -> str | None:
    for i in range(tries):
        try:
            r = session.get(url, headers={"User-Agent": UA}, timeout=30)
            if r.status_code == 200:
                return r.text
            if r.status_code == 404:
                return None
        except requests.RequestException:
            pass
        time.sleep(2 * (i + 1))
    return None


def smartlab_dividends(session: requests.Session, ticker: str) -> list[dict]:
    """smart-lab.ru/q/<T>/dividend/: ао и ап эмитента в одной таблице, с датой T-1."""
    text = fetch_page(session, f"https://smart-lab.ru/q/{ticker}/dividend/")
    out, canceled = [], []
    for rows in html_tables(text or "", canceled):
        hdr_i = next((i for i, r in enumerate(rows) if "дата отсечки" in r), None)
        if hdr_i is None:
            continue
        hdr = rows[hdr_i]
        idx = {k: hdr.index(k) for k in ("Тикер", "дата T-1", "дата отсечки", "Период", "дивиденд") if k in hdr}
        if len(idx) < 5:
            continue
        price_i = hdr.index("Цена акции") if "Цена акции" in hdr else None
        for r in rows[hdr_i + 1:]:
            if len(r) < len(hdr):
                continue
            reg = parse_ru_date(r[idx["дата отсечки"]])
            if not reg:
                continue
            out.append({
                "ticker": r[idx["Тикер"]],
                "t1": parse_ru_date(r[idx["дата T-1"]]),
                "registry": reg,
                "period": r[idx["Период"]],
                "dividend": parse_num(r[idx["дивиденд"]]),
                "price": parse_num(r[price_i]) if price_i is not None else None,
                "announced": None,
                "status": status(reg, any(r is c for c in canceled)),
                "source": "smart-lab",
            })
    return out


def dohod_dividends(session: requests.Session, ticker: str) -> list[dict]:
    """dohod.ru: полная история с 2000-х, но без T-1 и по одному тикеру на страницу."""
    text = fetch_page(session, f"https://www.dohod.ru/ik/analytics/dividend/{ticker.lower()}")
    out = []
    for rows in html_tables(text or ""):
        if not rows or "Дата закрытия реестра" not in rows[0]:
            continue
        hdr = rows[0]
        ri, ai = hdr.index("Дата закрытия реестра"), hdr.index("Дата объявления дивиденда")
        yi, di = hdr.index("Год для учета дивиденда"), hdr.index("Дивиденд")
        for r in rows[1:]:
            if len(r) < len(hdr) or "прогноз" in r[ri]:
                continue
            reg = parse_ru_date(r[ri])
            if reg:
                out.append({
                    "ticker": ticker, "t1": None, "registry": reg, "period": r[yi],
                    "dividend": parse_num(r[di]), "price": None,
                    "announced": parse_ru_date(r[ai]), "status": status(reg), "source": "dohod.ru",
                })
    return out


def dividend_issuers(session: requests.Session, which: str) -> tuple[list[str], dict[str, str]]:
    """Эмитенты (по тикеру ао) и их префы. top40 — прежний список; all — все акции TQBR:
    преф (SECTYPE 2) с тикером <ао>P вешается на своё ао, преф без ао на бирже — сам себе эмитент."""
    if which == "top40":
        return list(TOP40), dict(PREFS)
    js = iss_get(session, f"engines/stock/markets/shares/boards/{BOARD}/securities.json",
                 {"iss.only": "securities", "securities.columns": "SECID,SECTYPE"})
    types = {r["SECID"]: r["SECTYPE"] for r in rows_to_dicts(js["securities"]) if r["SECTYPE"] in SHARE_TYPES}
    prefs = {t[:-1]: t for t, ty in types.items() if ty == "2" and t.endswith("P") and t[:-1] in types}
    attached = set(prefs.values())
    issuers = [t for t in TOP40 if t in types] + sorted(t for t in types if t not in TOP40 and t not in attached)
    return issuers, prefs


def run_dividends(outdir: Path, which: str = "all") -> int:
    session = make_session()
    ddir = outdir / "Дивиденды"
    ddir.mkdir(parents=True, exist_ok=True)
    since = START.date()
    records, notes = [], []
    issuers, prefs = dividend_issuers(session, which)
    log(f"эмитентов: {len(issuers)}, из них с префами отдельным тикером: {len(prefs)}")

    for n, base in enumerate(issuers, 1):
        owners = [base] + ([PREDECESSORS[base]] if base in PREDECESSORS else [])
        tickers = owners + ([prefs[base]] if base in prefs else [])
        sl = []
        for t in owners:
            sl += smartlab_dividends(session, t)
            time.sleep(1)
        # старый и новый тикер — одна бумага: FIVE на smart-lab и X5 на dohod.ru не должны задвоиться
        norm = {t: base for t in owners}
        seen = [(norm.get(r["ticker"], r["ticker"]), r["registry"]) for r in sl]
        extra = []
        for t in tickers:
            for r in dohod_dividends(session, t):
                # smart-lab точнее (есть T-1) — dohod.ru только добивает недостающее;
                # даты отсечки у источников расходятся на 1–3 дня, отсюда допуск в неделю
                key = norm.get(r["ticker"], r["ticker"])
                if not any(st == key and abs((sr - r["registry"]).days) <= 7 for st, sr in seen):
                    extra.append(r)
                    seen.append((key, r["registry"]))
            time.sleep(1)
        rows = [dict(r, issuer=base) for r in sl + extra if r["registry"] >= since and r["ticker"] in tickers]
        # одна и та же выплата может встретиться и на странице преемника
        uniq = {(r["ticker"], r["registry"], r["dividend"]): r for r in rows}
        rows = list(uniq.values())
        records += rows
        if not rows:
            notes.append(base)
        log(f"({n}/{len(issuers)}) {base}: {len(rows)} выплат с {since:%Y} "
            f"(smart-lab {sum(r['source'] == 'smart-lab' for r in rows)}, dohod.ru {sum(r['source'] == 'dohod.ru' for r in rows)})")

    order = {t: i for i, t in enumerate(issuers)}
    records.sort(key=lambda r: (order[r["issuer"]], r["ticker"], r["registry"]))
    path = ddir / "dividends_2016.xlsx"
    wb = xlsxwriter.Workbook(str(path))
    hf = wb.add_format({"bold": True, "bg_color": "#DCE6F1", "border": 1, "text_wrap": True, "valign": "vcenter"})
    df = wb.add_format({"num_format": "yyyy-mm-dd"})
    nf = wb.add_format({"num_format": "0.00####"})
    ws = wb.add_worksheet("dividends")
    head = ["Эмитент (тикер ао)", "Тикер", "Последний день покупки (T-1)", "Дата закрытия реестра",
            "Период", "Дивиденд, ₽ на акцию", "Цена акции, ₽", "Доходность, %", "Дата объявления", "Источник", "Статус"]
    ws.write_row(0, 0, head, hf)
    for i, r in enumerate(records, 1):
        ws.write(i, 0, r["issuer"])
        ws.write(i, 1, r["ticker"])
        for c, k in ((2, "t1"), (3, "registry"), (8, "announced")):
            if r[k]:
                ws.write_datetime(i, c, datetime.combine(r[k], datetime.min.time()), df)
        ws.write(i, 4, r["period"])
        if r["dividend"] is not None:
            ws.write_number(i, 5, r["dividend"], nf)
        if r["price"]:
            ws.write_number(i, 6, r["price"], nf)
            if r["dividend"] is not None:
                ws.write_number(i, 7, round(r["dividend"] / r["price"] * 100, 2))
        ws.write(i, 9, r["source"])
        ws.write(i, 10, r["status"])
    ws.autofilter(0, 0, len(records), len(head) - 1)
    ws.freeze_panes(1, 0)
    ws.set_row(0, 32)
    ws.set_column(0, 1, 11)
    ws.set_column(2, 3, 14)
    ws.set_column(4, 4, 16)
    ws.set_column(5, 8, 13)
    ws.set_column(9, 10, 11)

    info = wb.add_worksheet("info")
    for i, (k, v) in enumerate([
        ("Задача", "Дивиденды по 40 бумагам выгрузки минутных свечей (+ префы SBERP, TATNP, SNGSP, BANEP)" if which == "top40"
         else f"Дивиденды по всем акциям {BOARD}: {len(issuers)} эмитентов; префы вида <ао>P записаны под своим эмитентом"),
        ("Период", f"дата закрытия реестра с {since:%Y-%m-%d}"),
        ("Выплат", len(records)),
        ("Статус", "выплачен — отсечка прошла; объявлен — отсечка ещё впереди; отменён — smart-lab пометил выплату отменённой "
                   "(GAZP 52,53 ₽ за 2021 год: акционеры отказались 30.06.2022). Отменённые оставлены в файле, но в расчёты не идут"),
        ("Единицы", "₽ на одну акцию в текущих единицах: источники пересчитывают старые выплаты на сплиты так же, как ISS цены "
                    "(GMKN 1:100, VTBR 5000:1, T); для FIVE и ENPL — на одну GDR, обменянную 1:1"),
        ("Без выплат за период", ", ".join(notes) or "—"),
        ("Склейка тикеров", ", ".join(f"{b} ← {p}" for b, p in PREDECESSORS.items())),
        ("Источник 1", "smart-lab.ru/q/<ТИКЕР>/dividend/ — даёт дату T-1 (последний день покупки под дивиденд)"),
        ("Источник 2", "dohod.ru/ik/analytics/dividend/<тикер> — добивает выплаты, которых нет на smart-lab; T-1 там нет"),
        ("Почему не MOEX", "дивиденды в ISS (/iss/cci/corp-actions/dividends) теперь только по платной подписке"),
        ("Как читать T-1", "с 31.07.2023 режим T+1: T-1 = рабочий день до отсечки; до этого T+2: два рабочих дня до отсечки"),
        ("Сформировано", f"{datetime.now():%Y-%m-%d %H:%M:%S}"),
    ]):
        info.write(i, 0, k, hf)
        info.write(i, 1, v)
    info.set_column(0, 0, 24)
    info.set_column(1, 1, 110)
    wb.close()

    with open(ddir / "dividends_2016.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["issuer", "ticker", "t1", "registry", "period", "dividend", "price", "announced", "source", "status"])
        for r in records:
            w.writerow([r["issuer"], r["ticker"], r["t1"] or "", r["registry"], r["period"],
                        r["dividend"] if r["dividend"] is not None else "", r["price"] or "",
                        r["announced"] or "", r["source"], r["status"]])
    log(f"ГОТОВО: {len(records)} выплат -> {path}")
    if notes:
        log(f"без выплат с {since:%Y}: {', '.join(notes)}")
    return 0


# ───────────────────────────── свечи ─────────────────────────────

# Типы бумаг ISS на TQBR, которые считаем акциями: 1 — обыкновенные,
# 2 — привилегированные, D — депозитарные расписки. Остальное (J, 9, A, B) — паи фондов.
SHARE_TYPES = {"1", "2", "D"}


def universe(session: requests.Session, which: str) -> tuple[list[str], dict[str, str]]:
    """Список тикеров и их названия: top40 — фиксированный топ, all — все акции, что сейчас на TQBR."""
    if which == "top40":
        names = {}
        for t in TOP40:
            js = iss_get(session, f"securities/{t}.json", {"iss.only": "description"})
            names[t] = next((r["value"] for r in rows_to_dicts(js["description"]) if r["name"] == "NAME"), t)
        return list(TOP40), names
    js = iss_get(session, f"engines/stock/markets/shares/boards/{BOARD}/securities.json",
                 {"iss.only": "securities", "securities.columns": "SECID,SECNAME,SECTYPE"})
    rows = [r for r in rows_to_dicts(js["securities"]) if r["SECTYPE"] in SHARE_TYPES]
    names = {r["SECID"]: r["SECNAME"] for r in rows}
    # сначала топ-40 в прежнем порядке, дальше остальные по алфавиту
    tickers = [t for t in TOP40 if t in names] + sorted(t for t in names if t not in TOP40)
    return tickers, names


def plan_jobs(session: requests.Session, until: datetime, tickers: list[str]) -> list[tuple[str, str, int, datetime, datetime]]:
    """(тикер, secid, год, from, till) — по году на задачу, с учётом склейки тикеров."""
    jobs = []
    for base in tickers:
        segs = []
        b = minute_borders(session, base)
        if b:
            segs.append((base, max(b[0], START), min(b[1], until)))
        pred = PREDECESSORS.get(base)
        if pred:
            pb = minute_borders(session, pred)
            if pb:
                cut = b[0] if b else until
                segs.append((pred, max(pb[0], START), min(pb[1], cut.replace(hour=0, minute=0, second=0))))
        for secid, a, z in segs:
            for y in range(a.year, z.year + 1):
                lo, hi = max(a, datetime(y, 1, 1)), min(z, datetime(y, 12, 31, 23, 59, 59))
                if lo < hi:
                    jobs.append((base, secid, y, lo, hi))
    return jobs


def download_year(job, cache: Path, current_year: int) -> tuple[str, str, int, int, str | None]:
    """Свечи одной бумаги за год в <cache>/<secid>_<год>.csv.gz. Готовые прошлые годы пропускаются."""
    base, secid, year, lo, hi = job
    path = cache / f"{secid}_{year}.csv.gz"
    if path.exists() and year < current_year:
        return base, secid, year, -1, None
    session = make_session()
    url = f"engines/stock/markets/shares/boards/{BOARD}/securities/{secid}/candles.json"
    tmp = path.with_suffix(".part")
    n = 0
    try:
        with gzip.open(tmp, "wt", newline="") as f:
            w = csv.writer(f)
            w.writerow(COLS)
            # по месяцам: глубокий start= на годовом окне ISS отдаёт медленно
            m = lo.month
            while m <= hi.month:
                a = max(lo, datetime(year, m, 1))
                z = min(hi, datetime(year + (m == 12), m % 12 + 1, 1)) if m < 12 else hi
                start = 0
                while True:
                    js = iss_get(session, url, {
                        "interval": 1, "from": a.strftime("%Y-%m-%d %H:%M:%S"),
                        "till": z.strftime("%Y-%m-%d %H:%M:%S"), "start": start,
                        "candles.columns": ",".join(COLS),
                    })
                    data = js["candles"]["data"]
                    # till включительно: свеча ровно в 00:00 1-го числа попадёт в следующий месяц
                    rows = [r for r in data if m == 12 or parse_dt(r[0]) < datetime(year, m + 1, 1)]
                    w.writerows(rows)
                    n += len(rows)
                    if len(data) < PAGE:
                        break
                    start += len(data)
                m += 1
        tmp.replace(path)
        return base, secid, year, n, None
    except Exception as e:  # noqa: BLE001 — ошибку отдаём в сводку, остальные тикеры качаются
        tmp.unlink(missing_ok=True)
        return base, secid, year, n, str(e)


def cache_stats(parts: list[str]) -> tuple[int, str | None, str | None]:
    """Число свечей, первая и последняя — прямо из gzip-csv кэша."""
    n, first, last = 0, None, None
    for p in parts:
        with gzip.open(p, "rt", newline="") as f:
            next(f)
            for line in f:
                n += 1
                if first is None:
                    first = line.split(",", 1)[0]
                last = line
    return n, first, last.split(",", 1)[0] if last else None


def write_xlsx(args: tuple[str, int, list[str], str, str]) -> tuple[str, int, int, str | None, str | None, str | None]:
    """Кэш одного тикера за год (возможно, из двух secid) -> .xlsx. Для ProcessPool.
    Если xlsx новее всех своих частей кэша, он не пересобирается — только считается статистика."""
    base, year, parts, out, name = args
    try:
        if os.path.exists(out) and os.path.getmtime(out) >= max(os.path.getmtime(p) for p in parts):
            n, first, last = cache_stats(parts)
            return base, year, n, first, last, "skip"
        wb = xlsxwriter.Workbook(out, {"constant_memory": True, "default_date_format": "yyyy-mm-dd hh:mm"})
        hf = wb.add_format({"bold": True, "bg_color": "#DCE6F1", "border": 1})
        pf = wb.add_format({"num_format": "0.00####"})
        vf = wb.add_format({"num_format": "#,##0"})
        mf = wb.add_format({"num_format": "#,##0.00"})
        df = wb.add_format({"num_format": "yyyy-mm-dd hh:mm"})
        ws = wb.add_worksheet("minute_candles")
        ws.write_row(0, 0, ["BEGIN (МСК)", "END (МСК)", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME", "VALUE", "SECID"], hf)
        ws.freeze_panes(1, 0)
        ws.set_column(0, 1, 17)
        ws.set_column(2, 5, 11)
        ws.set_column(6, 7, 16)
        i, first, last, secids = 0, None, None, []
        for p in parts:  # части идут по времени: сначала старый тикер, потом новый
            secid = Path(p).name.rsplit("_", 1)[0]
            with gzip.open(p, "rt", newline="") as f:
                rd = csv.reader(f)
                next(rd)
                for r in rd:
                    i += 1
                    if i == 1:
                        first = r[0]
                    ws.write_datetime(i, 0, parse_dt(r[0]), df)
                    ws.write_datetime(i, 1, parse_dt(r[1]), df)
                    for c in range(2, 6):
                        ws.write_number(i, c, float(r[c]), pf)
                    ws.write_number(i, 6, float(r[6]), vf)
                    ws.write_number(i, 7, float(r[7]), mf)
                    ws.write_string(i, 8, secid)
                    last = r[0]
            if secid not in secids:
                secids.append(secid)
        info = wb.add_worksheet("info")
        for k, (a, b) in enumerate([
            ("Тикер", base), ("Бумага", name), ("Год", year), ("Режим торгов", BOARD),
            ("SECID в данных", ", ".join(secids)), ("Свечей", i),
            ("Первая свеча", first or "—"), ("Последняя свеча", last or "—"),
            ("Источник", f"{ISS}/engines/stock/markets/shares/boards/{BOARD}/securities/<SECID>/candles.json"),
            ("Выгружено", f"{datetime.now():%Y-%m-%d %H:%M:%S}"),
        ]):
            info.write(k, 0, a, hf)
            info.write(k, 1, b)
        info.set_column(0, 0, 18)
        info.set_column(1, 1, 90)
        wb.close()
        return base, year, i, first, last, None
    except Exception as e:  # noqa: BLE001
        return base, year, 0, None, None, str(e)


def run_candles(outdir: Path, workers: int, xlsx_workers: int, which: str = "all") -> int:
    t0 = time.time()
    session = make_session()
    now = datetime.now().replace(microsecond=0)
    cache = outdir / "_cache"
    cache.mkdir(parents=True, exist_ok=True)

    tickers, names = universe(session, which)
    log(f"бумаг: {len(tickers)} ({which})")
    jobs = plan_jobs(session, now, tickers)
    log(f"задач (бумага × год): {len(jobs)}; период {START:%Y-%m-%d} .. {now:%Y-%m-%d %H:%M}; потоков {workers}")
    errors, done = [], 0
    with ThreadPoolExecutor(workers) as ex:
        futs = [ex.submit(download_year, j, cache, now.year) for j in jobs]
        for fut in as_completed(futs):
            base, secid, year, n, err = fut.result()
            done += 1
            tag = f"({done}/{len(jobs)}) {secid} {year}"
            if err:
                errors.append(f"{secid} {year}: {err}")
                log(f"{tag}: ОШИБКА {err}")
            elif n >= 0:
                log(f"{tag}: {n:,} свечей".replace(",", " "))
    log(f"загрузка завершена за {(time.time() - t0) / 60:.1f} мин")
    if errors:
        log(f"с ошибками {len(errors)} задач — перезапусти команду, готовые годы не перекачиваются")

    # группируем кэш по (тикер, год): старый тикер идёт раньше нового
    groups: dict[tuple[str, int], list[str]] = {}
    for base, secid, year, lo, _ in sorted(jobs, key=lambda j: (j[0], j[2], j[3])):
        p = cache / f"{secid}_{year}.csv.gz"
        if p.exists():
            groups.setdefault((base, year), []).append(str(p))
    tasks = []
    for (base, year), parts in groups.items():
        d = outdir / base
        d.mkdir(exist_ok=True)
        tasks.append((base, year, parts, str(d / f"{base}_{year}_1min.xlsx"), names[base]))

    log(f"пишу Excel: {len(tasks)} файлов, процессов {xlsx_workers}")
    stats: dict[str, dict] = {}
    with ProcessPoolExecutor(xlsx_workers) as ex:
        for fut in as_completed([ex.submit(write_xlsx, t) for t in tasks]):
            base, year, n, first, last, err = fut.result()
            skipped = err == "skip"
            if skipped:
                err = None
            if err:
                errors.append(f"{base}_{year}_1min.xlsx: {err}")
                log(f"{base} {year}: ОШИБКА записи {err}")
                continue
            s = stats.setdefault(base, {"rows": 0, "first": None, "last": None, "years": {}})
            s["rows"] += n
            s["years"][year] = n
            if first and (not s["first"] or first < s["first"]):
                s["first"] = first
            if last and (not s["last"] or last > s["last"]):
                s["last"] = last
            if not skipped:
                log(f"{base}_{year}_1min.xlsx: {n:,} строк".replace(",", " "))

    summary = "_TOP40_summary.xlsx" if which == "top40" else "_ALL_summary.xlsx"
    write_summary(outdir / summary, tickers, names, stats, now, errors, which)
    total = sum(s["rows"] for s in stats.values())
    log(f"ГОТОВО за {(time.time() - t0) / 60:.1f} мин; всего свечей: {total:,}".replace(",", " "))
    if errors:
        log("с ошибками: " + "; ".join(errors))
    return 1 if errors else 0


def write_summary(path: Path, tickers: list[str], names: dict, stats: dict, now: datetime,
                  errors: list[str], which: str) -> None:
    wb = xlsxwriter.Workbook(str(path))
    hf = wb.add_format({"bold": True, "bg_color": "#DCE6F1", "border": 1, "text_wrap": True, "valign": "vcenter"})
    nf = wb.add_format({"num_format": "#,##0"})
    years = list(range(START.year, now.year + 1))

    ws = wb.add_worksheet("tickers")
    head = ["#", "Тикер", "Наименование", "SECID в данных", "Свечей всего", "Первая свеча", "Последняя свеча"] + [str(y) for y in years]
    ws.write_row(0, 0, head, hf)
    for i, t in enumerate(tickers, 1):
        s = stats.get(t, {"rows": 0, "first": None, "last": None, "years": {}})
        ws.write(i, 0, i)
        ws.write(i, 1, t)
        ws.write(i, 2, names.get(t, ""))
        ws.write(i, 3, ", ".join([PREDECESSORS[t], t] if t in PREDECESSORS else [t]))
        ws.write_number(i, 4, s["rows"], nf)
        ws.write(i, 5, s["first"] or "—")
        ws.write(i, 6, s["last"] or "—")
        for c, y in enumerate(years, 7):
            if y in s["years"]:
                ws.write_number(i, c, s["years"][y], nf)
    ws.autofilter(0, 0, len(tickers), len(head) - 1)
    ws.freeze_panes(1, 3)
    ws.set_column(2, 2, 34)
    ws.set_column(3, 3, 14)
    ws.set_column(4, 6, 16)
    ws.set_column(7, 7 + len(years), 9)

    info = wb.add_worksheet("info")
    for i, (k, v) in enumerate([
        ("Задача", "Минутные свечи MOEX с 2016 года по топ-40 из выгрузки 27.09.2026" if which == "top40" else
         f"Минутные свечи MOEX с 2016 года по всем акциям, торгующимся на {BOARD} на {now:%d.%m.%Y} "
         f"(обыкновенные, привилегированные, депозитарные расписки; без паёв фондов): {len(tickers)} бумаг"),
        ("Период", f"{START:%Y-%m-%d} .. {now:%Y-%m-%d %H:%M}"),
        ("Режим торгов", BOARD),
        ("Раскладка", "<ТИКЕР>/<ТИКЕР>_<ГОД>_1min.xlsx — лист Excel не вмещает 10 лет минуток"),
        ("Склейка тикеров", "; ".join(f"{b}: до первой свечи {b} — свечи {p}" for b, p in PREDECESSORS.items())
         + "; T: историю TCSG ISS уже отдаёт под T"),
        ("Всего минутных свечей", sum(s["rows"] for s in stats.values())),
        ("Ошибки", "; ".join(errors) or "нет"),
        ("Кэш", "_cache/<SECID>_<ГОД>.csv.gz — те же данные в gzip-csv, читаются pandas быстрее xlsx"),
        ("Дивиденды", "Дивиденды/dividends_2016.xlsx"),
        ("Источник", "MOEX ISS API, https://iss.moex.com/iss/reference/"),
        ("Часовой пояс данных", "Europe/Moscow"),
        ("Сформировано", f"{datetime.now():%Y-%m-%d %H:%M:%S}"),
    ]):
        info.write(i, 0, k, hf)
        info.write(i, 1, v)
    info.set_column(0, 0, 22)
    info.set_column(1, 1, 120)
    wb.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Минутные свечи MOEX с 2016 года и дивиденды по топ-40")
    ap.add_argument("what", choices=["dividends", "candles"])
    ap.add_argument("--outdir", default=str(OUTDIR))
    ap.add_argument("--workers", type=int, default=4, help="параллельных загрузок (не жадничать с ISS)")
    ap.add_argument("--xlsx-workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--universe", choices=["all", "top40"], default="all",
                    help="all — все акции TQBR (по умолчанию), top40 — прежний фиксированный топ-40")
    a = ap.parse_args()
    outdir = Path(a.outdir).expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    log(f"папка результатов: {outdir}")
    if a.what == "dividends":
        return run_dividends(outdir, a.universe)
    return run_candles(outdir, a.workers, a.xlsx_workers, a.universe)


if __name__ == "__main__":
    sys.exit(main())
