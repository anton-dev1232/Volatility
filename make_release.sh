#!/bin/zsh
# Упаковывает большие данные и загружает их во вложения релиза «data» на GitHub.
# Запуск из корня репозитория после докачки свечей и пересчёта волатильности:
#     ./make_release.sh
# Лимит GitHub — 2 ГБ на файл, поэтому кэш свечей (~2,4 ГБ) режется на два zip
# (без сжатия: csv.gz уже сжаты).
set -e
cd "$(dirname "$0")"
REPO=anton-dev1232/Volatility
mkdir -p release
rm -f release/candles_cache_part1.zip release/candles_cache_part2.zip

ls Свечи_2016/_cache/*.csv.gz | sort > release/files.txt
n=$(( ($(wc -l < release/files.txt) + 1) / 2 ))
head -n $n release/files.txt > release/files1.txt
tail -n +$((n + 1)) release/files.txt > release/files2.txt
zip -0 -q release/candles_cache_part1.zip -@ < release/files1.txt
zip -0 -q release/candles_cache_part2.zip -@ < release/files2.txt
ls -lh release/*.zip

if ! gh release view data --repo $REPO >/dev/null 2>&1; then
  gh release create data --repo $REPO --title "Данные: свечи и панель волатильности" \
    --notes "Большие файлы, которые не лежат в git. Скачать и разложить по местам: ./get_data.sh"
fi
gh release upload data --repo $REPO --clobber \
  release/candles_cache_part1.zip release/candles_cache_part2.zip \
  volatility_all/output/volatility_panel.parquet
echo "ГОТОВО: https://github.com/$REPO/releases/tag/data"
