# Amnezia keybot

Telegram-бот, который создаёт гостевые ключи AmneziaWG для нескольких VPN-серверов. Бот один: локальный AmneziaWG обслуживается через docker socket этой машины, остальные — по SSH.

Ключ может запросить любой пользователь Telegram. `ADMIN_IDS` нужен для `/admin` и `/add_server`.

## Что умеет

### Пользователи
- кнопка **Ключ vpn://** — ссылка и файл `.vpn` для приложения AmneziaVPN
- кнопка **Файл .conf** — нативный конфиг AmneziaWG
- кнопка **Оба формата** — и то, и другое
- выбор сервера, если их несколько
- каждый запрос добавляет нового peer в `awg0.conf` и `clientsTable`

### Администраторы
- `/admin` — список, добавление и удаление серверов
- `/add_server <имя> <host:port>` — добавить сервер
  - локальный пример: `/add_server AmneziaWG 189.12.54.24:33432`
  - удалённый пример: `/add_server ES 132.243.66.37:33432`
  - опции: `--container`, `--ssh-host`, `--ssh-user`, `--ssh-port`, `--dns1`, `--dns2`, `--mtu`, `--keepalive`, `--server-name`

Имя контейнера бот берёт с самой машины: `docker ps`. Сначала используется уже сохранённое имя, если такой контейнер запущен, иначе `amnezia-awg2`, иначе `amnezia-awg`, иначе единственный контейнер, в имени которого есть `awg`. Найденное имя записывается в `servers.db`.

## Запуск

```bash
cp .env.example .env
# пропиши BOT_TOKEN и ADMIN_IDS
mkdir -p ssh bot_data
chmod 700 ssh
ssh-keygen -t ed25519 -f ssh/id_ed25519 -N "" -C amnezia-keybot
chmod 600 ssh/id_ed25519
docker compose build
docker compose up -d
```

Бот монтирует:
- `/var/run/docker.sock` — локальный Docker
- `./bot_data` → `/data` — SQLite и `known_hosts`
- `./ssh` → `/ssh` только для чтения — ключ, которым бот ходит на другие серверы
- `/proc/net/fib_trie` — запасной способ увидеть адреса хоста. Если в этом файле нет `SERVER_ENDPOINT`, бот один раз читает таблицу маршрутов через короткий контейнер с сетью хоста и считает эти адреса локальными.

## Удалённый сервер

На каждой другой машине с AmneziaWG один раз добавь публичный ключ бота:

```bash
# на удалённом сервере, под root
mkdir -p /root/.ssh
chmod 700 /root/.ssh
cat amnezia-keybot.pub >> /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
```

Строка ключа лежит в `ssh/id_ed25519.pub`. Если SSH отвечает `Permission denied`, бот присылает эту строку в Telegram и просит дописать её в `/root/.ssh/authorized_keys`.

Команда на удалённой машине выглядит так: `ssh root@host docker exec …`. Порт SSH по умолчанию 22, пользователь — `root`. Их можно задать через `--ssh-port` и `--ssh-user`. Для адреса этой машины (или пустого `ssh_host`) бот остаётся на локальном `docker exec` и контейнере `amnezia-awg2`.

## Конфигурация

### Переменные окружения (`.env`)

| Переменная | По умолчанию | Описание |
|---|---|---|
| `BOT_TOKEN` | — | Telegram Bot API токен |
| `ADMIN_IDS` | пусто | Telegram user id администраторов через запятую |
| `AWG_CONTAINER` | `amnezia-awg2` | Контейнер первого локального сервера |
| `SERVER_ENDPOINT` | `83.98.165.13:33432` | Endpoint первого сервера, `host:port` |
| `DNS1` | `1.1.1.1` | DNS по умолчанию |
| `DNS2` | `1.0.0.1` | DNS по умолчанию |
| `MTU` | `1280` | MTU по умолчанию |
| `KEEPALIVE` | `25` | PersistentKeepalive по умолчанию |
| `SERVER_NAME` | `AmneziaWG` | Имя первого сервера, если база ещё пустая |

`/home/change_ip.sh` переписывает `SERVER_ENDPOINT` в `.env` и запасное значение `os.getenv("SERVER_ENDPOINT", "...")` в `bot/awg.py`. Эта строка в `awg.py` должна оставаться одной.

### Пример

```
/add_server ES 132.243.66.37:33432
/add_server DE 203.0.113.10:33432 --ssh-user root --ssh-port 22 --dns1 1.1.1.1 --dns2 1.0.0.1
/add_server AmneziaWG 189.12.54.24:33432 --container amnezia-awg2
```

Удаление: `/admin` → «Удалить сервер».

## Как это работает

1. База `/data/servers.db` хранит endpoint, контейнер и SSH (`ssh_host`, `ssh_user`, `ssh_port`).
2. Перед выдачей ключа бот снова смотрит `docker ps` и при необходимости обновляет имя контейнера.
3. Локальный сервер: `docker exec` через сокет хоста.
4. Другой сервер: `ssh` с ключом `/ssh/id_ed25519`, `BatchMode`, `IdentitiesOnly` и `known_hosts` в `/data/known_hosts`. PSK передаётся через `docker exec -i … tee`, затем `awg set`.
5. На один сервер (SSH-хост + endpoint) приходится один asyncio-lock, общий для всех запросов.

## Структура

```
bot/
├── bot.py
├── awg.py
├── servers.py
├── vpnuri.py
├── Dockerfile
└── requirements.txt
ssh/          # ключ бота, в git не входит
bot_data/     # база, в git не входит
```
