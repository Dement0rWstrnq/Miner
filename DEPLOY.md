# Развёртывание на Ubuntu VM (боевой режим)

Приложение целиком (панель + MongoDB) упаковано в Docker: `Dockerfile` +
`docker-compose.yml`. Ниже — пошаговая инструкция для чистой Ubuntu Server.

## 1. Что понадобится

- **Ubuntu Server 22.04 / 24.04 LTS** с доступом по SSH.
- **Docker Engine + Docker Compose plugin** (устанавливается ниже).
- **Аккаунт Bybit** с API-ключами (spot trading). Для демо-контура — ОТДЕЛЬНЫЕ
  демо-ключи.
- **Telegram-бот**: токен от [@BotFather](https://t.me/BotFather) и `chat_id`
  получателя (например, от [@userinfobot](https://t.me/userinfobot)).

## 2. Установка Docker на Ubuntu

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker "$USER"   # затем выйти и зайти снова, чтобы группа применилась
```

## 3. Получить код

```bash
git clone https://github.com/Dement0rWstrnq/Miner.git
cd Miner
```

## 4. Настроить `.env`

```bash
cp .env.example .env
nano .env
```

Заполните как минимум:

```
TELEGRAM_BOT_TOKEN=123456789:AA...        # токен бота от @BotFather
TELEGRAM_CHAT_ID=123456789                # ваш chat_id
```

`BYBIT_API_KEY` / `BYBIT_API_SECRET` нужны только для CLI-запуска `main.py`;
веб-панель вводит ключи прямо в форме. Файл `.env` в `.gitignore` — в репозиторий
не попадёт.

## 5. Запуск

```bash
docker compose up -d --build
docker compose logs -f app
```

Панель управления: `http://<IP_сервера>:5000`.

## 6. Обновление версии

```bash
git pull
docker compose up -d --build
```

## 7. Остановка и данные

```bash
docker compose down        # остановить контейнеры (данные Mongo сохранятся)
docker compose down -v     # + удалить данные MongoDB (volume mongo_data)
```

Состояние бота (сделки, активная сетка, статус) хранится в именованном volume
`mongo_data`, он переживает пересоздание контейнеров.

## 8. Безопасность

Панель слушает порт **5000 без TLS и без аутентификации** — **не открывайте её в
интернет напрямую**. Варианты:

- **SSH-туннель** (проще всего): `ssh -L 5000:localhost:5000 user@server`, затем
  открыть `http://localhost:5000` у себя.
- **Reverse-proxy** (nginx + Let's Encrypt) с basic-auth, наружу только 443.

Firewall (порт 5000 наружу не открываем):

```bash
sudo ufw allow 22
sudo ufw allow 443
sudo ufw enable
```

## 9. Время сервера

Бот подписывает запросы к Bybit и сверяет время с биржей. Держите часы
синхронизированными (`systemd-timesyncd` включён в Ubuntu по умолчанию):

```bash
timedatectl status
```

## Примечания по архитектуре

- В контейнере работает **один воркер gunicorn** — это обязательно: торговый поток
  запускается внутри процесса панели и должен существовать в единственном
  экземпляре (несколько воркеров дублировали бы бота).
- MongoDB внутри сети compose доступна приложению по имени `mongo` (см.
  `MONGO_URI` в `docker-compose.yml`).
