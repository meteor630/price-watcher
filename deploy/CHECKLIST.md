# Чек-лист владельца: сервер, дом, копии

Сайт — `https://prices.meteor630.ru` на арендном сервере (Aeza, Ubuntu). Дома — только worker (Windows) и приёмник
копий (Docker). Подробности и подъём сервера с нуля — `deploy/vps/RUNBOOK.md`.

## 1. Вход на сервер с ноутбука

Вход — только по SSH-ключу, пользователь `meteor` (sudo без пароля: пароля у него нет, root по SSH выключен).
SSH открыт только с разрешённых адресов (`sudo ufw status` показывает список).

1. На ноутбуке — свой ключ (один раз):
   ```powershell
   ssh-keygen -t ed25519 -f $HOME\.ssh\pw_edge_laptop
   ```
2. Добавить его на сервер — с ПК, где вход уже работает (файл `pw_edge_laptop.pub` перенести на ПК):
   ```powershell
   Get-Content pw_edge_laptop.pub | ssh pw-edge "cat >> ~/.ssh/authorized_keys"
   ```
3. Ноутбук в другой сети — разрешить его внешний адрес (узнать: https://ifconfig.me), с ПК:
   ```powershell
   ssh pw-edge "sudo ufw allow from <IP ноутбука> to any port 22 proto tcp"
   ```
   Если ни один ПК не входит (сменился домашний адрес) — консоль VNC в панели Aeza, вход `root` с паролем панели,
   та же команда без `sudo`.
4. На ноутбуке в `$HOME\.ssh\config`:
   ```
   Host pw-edge
       HostName 45.15.146.106
       User meteor
       IdentityFile ~/.ssh/pw_edge_laptop
       IdentitiesOnly yes
       HostKeyAlgorithms ssh-ed25519
   ```
5. Первый вход `ssh pw-edge`: отпечаток ключа сервера должен быть
   `SHA256:zPYEnoA8MTWyAa8XZffeXhYT8hhz3uz8W5gwL8na3Zw`. Другой — не соглашаться.

Убрать доступ ноутбука: удалить его строку из `~/.ssh/authorized_keys` на сервере и `sudo ufw delete allow from <IP> to any port 22 proto tcp`.

## 2. Сервер: состояние, журнал, перезапуск

Все команды — с ПК или ноутбука. Пример целиком:

```powershell
ssh pw-edge "cd /opt/price-watcher/deploy/vps && sudo docker compose --env-file /srv/secrets/pricewatch/compose.env ps"
```

| Что | Команда (внутри `ssh pw-edge "cd /opt/price-watcher/deploy/vps && …"`) |
|---|---|
| Состояние контейнеров | `sudo docker compose --env-file /srv/secrets/pricewatch/compose.env ps` |
| Журнал сайта (последние 200 строк) | `… logs --tail 200 app` (так же `scheduler`, `caddy`, `db`) |
| Перезапустить сайт | `… restart app` |
| Перезапустить всё | `sudo sh up.sh` |
| Обновить код с GitHub | `cd /opt/price-watcher && git pull --ff-only && sudo sh deploy/vps/up.sh` |
| Сайт жив | с любого компьютера: `curl -fsS https://prices.meteor630.ru/healthz` |
| Место на диске | `df -h /` и `sudo docker system df` |
| Перезагрузить сервер | `sudo reboot` — контейнеры поднимутся сами |

Обновления Ubuntu ставятся сами (unattended-upgrades), старые образы Docker чистятся раз в неделю.

## 3. Секреты

- На сервере — только в `/srv/secrets/pricewatch/` (`compose.env`, `server.env`, права 600). Не выводить в терминал и чат.
- Дома: `worker.env` (токен worker), `pull.env` (токен приёмника копий), `deploy/home/.env` (папка копий).
- Закрытый ключ age (расшифровка копий) — только у владельца, не на сервере и не в папке проекта.
- Новый токен worker: `… exec -T app python -m pricewatch.bootstrap rotate-worker-token --name <имя>` — вывод сразу в `worker.env`.
- Новый токен приёмника копий: `… exec -T app python -m pricewatch.bootstrap rotate-backup-reader-token --name home` → `pull.env`.

## 4. Копии

- Сервер делает копию каждый день в 04:30 МСК, хранит две последние.
- Дом (контейнер `backup-pull`) забирает их при старте и в 07:00, хранит 30 суток в `D:\pricewatch-backups`.
- Нет копии или дом не забирал 36 часов — уведомление в колокольчике сайта.
- Раз в месяц — проверка восстановления на ПК (временная база без сети):
  ```powershell
  powershell -ExecutionPolicy Bypass -File deploy\windows\restore-check.ps1 -Key <файл ключа age>
  ```
- Восстановление сервера из копии — `deploy/vps/RUNBOOK.md`, раздел 4.

Приёмник дома:

```powershell
cd C:\price-watcher\deploy\home; docker compose up -d; docker compose logs --tail 50 backup-pull
```

## 5. Worker дома

| Что | Команда (в `C:\price-watcher`) |
|---|---|
| Включить автозапуск и запустить | `powershell -File deploy\windows\autostart.ps1` |
| Остановить и убрать автозапуск | `powershell -File deploy\windows\autostart.ps1 -Stop` |
| Журнал | `logs\worker.log` (больше 10 МБ — `logs\worker.log.1`) |
| Список разрешённых магазинов | `uv run python -m pricewatch.worker.allow list` |
| Добавить магазин | `uv run python -m pricewatch.worker.allow add <домен>` |

Настройки — `worker.env`: суточный лимит заданий `PRICEWATCH_WORKER_DAILY_TASK_LIMIT`, полосы `PRICEWATCH_WORKER_LANES`,
вкладки Chrome `PRICEWATCH_WORKER_BROWSER_TABS`. Коды выхода без перезапуска: 2 — настройки или список доменов,
4 — токен не принят, 5 — суточный лимит, 6 — ответ сервера не по схеме.

Компьютер выключен — сайт работает, проверки цен ждут; worker вернётся и доделает очередь.

## 6. Следы старого сервера — убрать

- [ ] Telegram-бот: старый токен лежал на старом сервере — в @BotFather `/revoke`. На новом сервере бот ещё
      не запущен (отдельная задача): новый токен потом вставляется в файл на сервере, не в чат.
- [ ] GitHub → репозиторий → Settings → Deploy keys: удалить ключи старого сервера (новый сервер клонирует публичный
      репозиторий без ключа).
- [ ] На ПК удалить файлы старой схемы (в git их нет): `deploy\home\backup-ssh\` (ключ отправки копий),
      `deploy\home\tunnel.conf` (WireGuard), `backup.env` (дома больше не нужен).
- [ ] `ssh-keygen -R <IP старого сервера>` — убрать его ключ из `known_hosts`.
- [ ] В панели старого провайдера — убедиться, что сервер удалён и не оплачивается.
