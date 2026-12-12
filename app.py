import logging

from flask import Flask
from web.routes import web_blueprint

# Единая настройка логирования для боевого запуска (gunicorn/wsgi:app и python app.py).
# Под gunicorn main.py не исполняется, поэтому без этого вызова INFO-логи бота
# (Подсейв, аудит, баланс, правила A/B) не попадали бы в `docker compose logs` -
# выводились бы только ошибки (ERROR/WARNING).
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

app = Flask(__name__)

# Регистрируем вынесенные роуты через Blueprint
app.register_blueprint(web_blueprint)

if __name__ == '__main__':
    app.run(debug=True, port=5000, use_reloader=False)