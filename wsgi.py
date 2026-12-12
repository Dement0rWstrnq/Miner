"""
Боевая точка входа для gunicorn (Ubuntu / Docker).

Flask-приложение живёт в app.py; под gunicorn блок `if __name__ == '__main__'`
не исполняется, поэтому сервером управляет gunicorn (без debug и reloader).
Один воркер обязателен: торговый поток запускается внутри процесса панели и
должен существовать в единственном экземпляре.
"""
from app import app

if __name__ == "__main__":
    # Локальная проверка без gunicorn: python wsgi.py
    app.run(host="0.0.0.0", port=5000, debug=False, use_reloader=False)
