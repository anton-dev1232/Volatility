"""
Функции для расчёта дневной волатильности по минутным свечам.

Соглашения:
- окно основной сессии 10:00–18:40, точки сетки 0..520 (минуты от 10:00);
- в точке j — последняя цена сделки до момента 10:00 + j минут (previous tick);
- все меры — дисперсия логарифмической доходности за день (не годовая, не в %).
  Перевод в годовую волатильность: 100 * sqrt(252 * var).
"""
import numpy as np
import pandas as pd

WIN_START, WIN_END = 10 * 60, 18 * 60 + 40
N_MIN = WIN_END - WIN_START          # 520 минутных интервалов
MIN_CANDLES = 10


# ---------------------------------------------------------------- данные
def build_candles_from_xlsx(xlsx_dir, out_path):
    """Склеивает все *_1min.xlsx в один parquet (40 файлов читаются несколько минут)."""
    import glob, os
    frames = []
    for f in sorted(glob.glob(os.path.join(xlsx_dir, '*_1min.xlsx'))):
        d = pd.read_excel(f, engine='openpyxl')
        d['T'] = os.path.basename(f).replace('_1min.xlsx', '')
        frames.append(d)
        print('прочитан', os.path.basename(f), len(d), 'свечей')
    df = pd.concat(frames, ignore_index=True)
    df = df.rename(columns={'BEGIN (МСК)': 'begin', 'END (МСК)': 'end', 'VALUE, RUB': 'VALUE'})
    os.makedirs(os.path.dirname(out_path) or '.', exist_ok=True)
    df.to_parquet(out_path, index=False)
    return df


def load_candles(path, xlsx_dir=None):
    """Минутные свечи всех акций. Если parquet нет — собирает его из эксель-файлов."""
    import os
    if os.path.exists(path):
        df = pd.read_parquet(path)
    elif xlsx_dir is not None:
        df = build_candles_from_xlsx(xlsx_dir, path)
    else:
        raise FileNotFoundError(f'{path} не найден и не указана папка с xlsx')
    df['date'] = df['begin'].dt.normalize()
    df['minute'] = df['begin'].dt.hour * 60 + df['begin'].dt.minute
    return df


def full_days(df):
    """Будни с полным расписанием: на рынке была вечерняя сессия."""
    evening = df[df.minute >= 19 * 60].groupby('date').size()
    return pd.DatetimeIndex(sorted(evening[evening > 3000].index))


def price_matrix(x, days):
    """Свечи одной бумаги -> log-цены: строки — дни, столбцы — точки 0..520."""
    x = x[x.date.isin(days)]
    inwin = (x.minute >= WIN_START) & (x.minute < WIN_END)
    n_cand = x[inwin].groupby('date').size()
    good = n_cand[n_cand >= MIN_CANDLES].index
    j = x.minute - WIN_START + 1                      # свеча 10:00 закрывается в точке 1
    x = x.assign(j=j.clip(lower=0))[(j <= N_MIN) & x.date.isin(good)]
    P = x.sort_values('begin').groupby(['date', 'j']).CLOSE.last().unstack()
    P = P.reindex(columns=range(N_MIN + 1)).ffill(axis=1).bfill(axis=1)
    return np.log(P)


def high_low(x, dates):
    """Максимум и минимум цены внутри окна 10:00–18:40 по минутным HIGH/LOW."""
    w = x[x.date.isin(dates) & (x.minute >= WIN_START) & (x.minute < WIN_END)]
    hl = w.groupby('date').agg(H=('HIGH', 'max'), L=('LOW', 'min'))
    return hl.reindex(dates)


# ---------------------------------------------------------------- сетки
def grid_returns(A, k, offset=0):
    idx = np.arange(offset, N_MIN + 1, k)
    return np.diff(A[:, idx], axis=1)


def rv_plain(A, k):
    """Обычная RV: одна сетка 10:00, 10:00+k, ..., последний (неполный) интервал до 18:40 тоже берём."""
    idx = np.unique(np.r_[np.arange(0, N_MIN + 1, k), N_MIN])
    return (np.diff(A[:, idx], axis=1) ** 2).sum(1)


def full_grid(k, o):
    """Сетка со сдвигом o, покрывающая всё окно: 0, o, o+k, o+2k, ..., 520.
    Неполные интервалы по краям (0→o и последний→520) остаются в сетке."""
    return np.unique(np.r_[0, np.arange(o, N_MIN + 1, k), N_MIN])


def n_bar(k):
    """Среднее число доходностей на k сдвинутых сетках full_grid."""
    return np.mean([len(full_grid(k, o)) - 1 for o in range(k)])


def rv_sub(A, k):
    """Subsampled RV: среднее RV по k сдвинутым сеткам, каждая покрывает всё окно.

    Края не отрезаем: если обрезать сетку и домножить RV на N/(k*m), это верно только
    при равномерной тряске в течение дня. На деле утро и конец сессии волатильнее (U-форма),
    и RV на крупном шаге получается заниженной."""
    out = [(np.diff(A[:, full_grid(k, o)], axis=1) ** 2).sum(1) for o in range(k)]
    return np.mean(out, axis=0)


def tsrv(A, k):
    """Two-scale RV (Zhang, Mykland, Aït-Sahalia 2005): медленная шкала k минут, быстрая 1 минута.

    rv_sub(k) = IV + 2w^2*n̄,  RV(1 мин) = IV + 2w^2*N.
    rv_sub(k) - (n̄/N)*RV1 = IV*(1 - n̄/N)  ->  делим на (1 - n̄/N) и получаем IV.
    Без деления (как на слайде) TSRV занижена на долю n̄/N ≈ 1/k: на 5 минутах это −20%,
    потому что минутная RV на этих данных — в основном сигнал, а не шум."""
    if k == 1:
        return np.full(A.shape[0], np.nan)
    rv1 = (np.diff(A, axis=1) ** 2).sum(1)
    q = n_bar(k) / N_MIN
    return (rv_sub(A, k) - q * rv1) / (1 - q)


def msrv_weights(M):
    """Веса Zhang (2006) для шкал K = 1..M: sum a = 1, sum a/K = 0 (шум сокращается)."""
    i = np.arange(1, M + 1)
    a = 12 * i / M ** 2 * (i / M - 0.5 - 1 / (2 * M)) / (1 - 1 / M ** 2)
    return a


def msrv(A, M):
    """Multi-scale RV: взвешенная сумма subsampled RV по шкалам 1..M минут."""
    a = msrv_weights(M)
    return sum(a[i] * rv_sub(A, i + 1) for i in range(M))


def parzen(x):
    x = np.abs(x)
    return np.where(x <= 0.5, 1 - 6 * x ** 2 + 6 * x ** 3, np.where(x <= 1, 2 * (1 - x) ** 3, 0.0))


def noise_to_signal(A, iv_step=20):
    omega2 = (np.diff(A, axis=1) ** 2).sum(1) / (2 * N_MIN)
    iv = np.maximum(rv_sub(A, iv_step), 1e-12)
    return omega2 / iv


def realized_kernel(A, k=1, xi2=None):
    """Realized kernel (Barndorff-Nielsen et al. 2008), ядро Парзена, своё H для каждого дня."""
    if xi2 is None:
        xi2 = noise_to_signal(A)
    n = N_MIN / k
    H = np.maximum(1, np.ceil(3.5134 * xi2 ** 0.4 * n ** 0.6)).astype(int)
    out = []
    for o in range(k):
        r = np.diff(A[:, full_grid(k, o)], axis=1)     # сетка на всё окно, без масштабирования
        m = r.shape[1]
        val = (r ** 2).sum(1)
        for h in range(1, min(H.max(), m - 1) + 1):
            val = val + 2 * parzen(h / (H + 1)) * (r[:, h:] * r[:, :-h]).sum(1)
        out.append(val)
    return np.mean(out, axis=0), H


# ---------------------------------------------------------------- range-оценки
def yang_zhang(o, c, u, d, n):
    """Yang–Zhang по скользящему окну из n дней (окно заканчивается днём t).
    o = ln(O_t/C_{t-1}), c = ln(C_t/O_t), u = ln(H_t/O_t), d = ln(L_t/O_t) — pd.Series по дням."""
    rs = u * (u - c) + d * (d - c)
    k = 0.34 / (1.34 + (n + 1) / (n - 1))
    VO = o.rolling(n, min_periods=n).var(ddof=1)
    VC = c.rolling(n, min_periods=n).var(ddof=1)
    VRS = rs.rolling(n, min_periods=n).mean()
    return VO + k * VC + (1 - k) * VRS
