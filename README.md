# Amnezia keybot

Telegram-бот, который создаёт гостевые ключи AmneziaWG на сервере с контейнером `amnezia-awg2`.

## Что умеет

- кнопка **Ключ vpn://** — ссылка и файл `.vpn` для приложения AmneziaVPN
- кнопка **Файл .conf** — нативный конфиг AmneziaWG
- кнопка **Оба формата** — и то, и другое
- каждый запрос добавляет нового peer в `awg0.conf` и `clientsTable`

## Запуск

```bash
cp .env.example .env
# пропиши BOT_TOKEN
make build
make run
```

Бот монтирует `/var/run/docker.sock` и управляет контейнером из `AWG_CONTAINER` (по умолчанию `amnezia-awg2`).

Опционально ограничь доступ списком Telegram user id в `ADMIN_IDS`.
