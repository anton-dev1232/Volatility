# Volatility — волатильность акций Мосбиржи

Минутные свечи всех акций TQBR с 2016 года, дивиденды и дневная волатильность,
посчитанная семью методами (RV, subsampled RV, TSRV, MSRV, realized kernel,
Rogers–Satchell, Yang–Zhang).

**Подробный гайд по папкам и файлам — [ГАЙД.md](ГАЙД.md).**
Методика и проверки расчёта — [volatility_all/README.md](volatility_all/README.md).

## Что лежит в репозитории, а что в релизе

В git — код, гайды и всё лёгкое: дивиденды, сводки, signature plots, шаги по бумагам
и годам, средняя волатильность. Тяжёлые данные (сжатые свечи 2,4 ГБ и панель
волатильности) лежат во вложениях к релизу
[`data`](https://github.com/anton-dev1232/Volatility/releases/tag/data).

## Как начать (у сокомандника)

```bash
git clone https://github.com/anton-dev1232/Volatility.git
cd Volatility
./get_data.sh          # скачает свечи и панель из релиза, поставит библиотеки, соберёт parquet
```

Нужны Python 3.11+ и [GitHub CLI](https://cli.github.com) (`brew install gh`, затем `gh auth login`).

## Как вносить изменения

```bash
git pull                       # забрать изменения сокомандника
# … правишь код …
git add -A && git commit -m "что сделал"
git push
```

Свечи и пересчитанную панель в git не коммить: `.gitignore` их и так не пустит.
Если данные обновились, загрузи новые файлы в релиз `data` (см. раздел «Обновить данные» в ГАЙД.md).

## Данные

Источник свечей — MOEX ISS (iss.moex.com). Дивиденды собраны со smart-lab.ru и dohod.ru.
Данные даны для учебного исследования. Условия их использования задают эти сайты.
