# Bybit Spot Martingale Grid Bot

Торговый бот для **спотового** рынка Bybit, реализующий стратегию
**мартингейл + сетка**. Дополняется Flask-веб-панелью для запуска, остановки и
мониторинга. Состояние (активная сетка, история сделок, статус) хранится в
**MongoDB**.

## Требования

- Python 3.10+ (разрабатывалось на 3.15), Windows.
- MongoDB на `mongodb://localhost:27017/` (для боевого запуска и веб-панели).
- Зависимости: см. `requirements.txt`.

## Установка

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Запуск

```powershell
# Боевой/демо запуск бота (CLI + приватный WebSocket)
$env:BYBIT_API_KEY="..."; $env:BYBIT_API_SECRET="..."; $env:BYBIT_SYMBOL="ETHUSDT"
.\.venv\Scripts\python.exe main.py

# Веб-панель управления: http://localhost:5000
.\.venv\Scripts\python.exe app.py

# Smoke-тест ядра на моках (без сети)
.\.venv\Scripts\python.exe test_bot.py

# Просмотр содержимого MongoDB
.\.venv\Scripts\python.exe view_db.py
```

## Бэктест на исторических свечах

```powershell
.\.venv\Scripts\python.exe backtest_engine.py                                  # ETHUSDT, часовые свечи, год
.\.venv\Scripts\python.exe backtest_engine.py --days 90 --interval 15 --verbose
.\.venv\Scripts\python.exe backtest_engine.py --drop-ws 0.3                    # проверка резервного аудита
.\.venv\Scripts\python.exe backtest_engine.py --synthetic --days 30            # офлайн, без сети
```

Бэктест скачивает реальную историю свечей Bybit (кэш в `backtest_cache/`),
подменяет MongoDB in-memory заглушкой (боевые данные не затрагиваются) и
прокручивает через виртуальную биржу **реальный код бота**.

## Структура

```
bot/          # ядро бота (миксины: core, orders, cycles, websocket)
web/          # Flask Blueprint (routes) + фоновый цикл и резервный аудит (background)
templates/    # одностраничная веб-панель
main.py       # CLI-запуск бота
app.py        # веб-панель
database.py   # слой MongoDB
backtest_engine.py  # офлайн-бэктест
```

Подробные правила проекта и подводные камни — в `.clinerules`.

## Секреты

API-ключи **не хранятся в коде** — задаются переменными окружения
`BYBIT_API_KEY` / `BYBIT_API_SECRET` перед запуском `main.py`.
Файлы `.env`, логи и виртуальное окружение исключены через `.gitignore`.
