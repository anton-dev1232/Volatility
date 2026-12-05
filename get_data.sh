#!/bin/zsh
# Скачивает большие данные из релиза «data» на GitHub и раскладывает их по местам.
# Нужен GitHub CLI (brew install gh; gh auth login). Запуск из корня репозитория:
#     ./get_data.sh
set -e
cd "$(dirname "$0")"
REPO=anton-dev1232/Volatility

mkdir -p release
gh release download data --repo $REPO --dir release --clobber
for z in release/candles_cache_part1.zip release/candles_cache_part2.zip; do
  if [ ! -f "$z" ]; then
    echo "В релизе пока нет $(basename $z) — данные ещё загружаются. Подожди и запусти ./get_data.sh снова."
    exit 1
  fi
done
echo "распаковываю свечи…"
for z in release/candles_cache_part1.zip release/candles_cache_part2.zip; do unzip -oq "$z"; done   # -> Свечи_2016/_cache/
mkdir -p volatility_all/output
cp release/volatility_panel.parquet volatility_all/output/

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
echo "собираю parquet со свечами…"
cd volatility_all && ../.venv/bin/python build_candles.py | tail -1
../.venv/bin/python export_by_year.py | tail -1
echo "ГОТОВО. Excel со свечами по тикерам: .venv/bin/python moex_2016_parser.py candles (заодно докачает свежие дни)"
