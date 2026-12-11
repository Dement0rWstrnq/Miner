from flask import Flask
from web.routes import web_blueprint

app = Flask(__name__)

# Регистрируем вынесенные роуты через Blueprint
app.register_blueprint(web_blueprint)

if __name__ == '__main__':
    app.run(debug=True, port=5000, use_reloader=False)