# scripts/verify — проверки YaJarvis только на чтение

Эти скрипты ничего не меняют на колонке: не ставят прошивку, не перезагружают и не меняют настройки.
Единственный не-GET запрос — `POST /api/login`, он открывает сессию панели. Пароль берётся из
Связки ключей macOS (аккаунт `panel`, сервис `YaJarvis-Midi`, а для семейной Миди —
`YaJarvis-Midi-Family`). Скрипт запоминает, какой сервис подошёл для каждого адреса, в
`~/.cache/yajarvis-verify/keychain-service.json` (там только имя сервиса). Пароль нигде не печатается
и не сохраняется. После неверного пароля колонка считает неудачную попытку; после 5 попыток вход
временно блокируется, поэтому не запускайте проверку в цикле с неверным паролем.

## smoke.sh

    scripts/verify/smoke.sh <host[:port]> [--out DIR] [--label NAME] [--expect-version V] [--keychain-service S]

Читает `/healthz`, затем после входа только GET: `/api/state`, `/api/plugins`, `/api/music`,
`/api/bluetooth`, `/api/speaker/group`, `/api/speaker/house`, `/api/timers`, `/api/stats`,
`/api/journal`, `/api/update`, `/api/wifi`, `/api/home`, `/api/home-assistant`, `/api/ha/status`,
`/api/hw/vqe`, `/api/train/wake/profiles`, `/api/people`, `/api/logs/hardware`,
`/api/logs?src=jarvis|alice|media`, `/api/logs/report`.

Пишет в каталог доказательств:
- `report.json` — проверки, статусы эндпоинтов и очищенный снимок состояния, с временем;
- `summary.txt` — короткий итог PASS/WARN/FAIL;
- `logs_*.txt`, `logs_report.txt` — хвосты журналов и отчёт для баг-репорта.

Код выхода: 0 — нет FAIL, 1 — есть FAIL, 2 — ошибка запуска. WARN не делает прогон неуспешным.

## fetch-logs.sh

    scripts/verify/fetch-logs.sh <host[:port]> [--out DIR] [--lines N] [--src jarvis|alice|media|all]

Скачивает живые журналы (до 2000 строк), `/api/logs/hardware` и `/api/logs/report`.

Перед сохранением всё дополнительно очищается от паролей, токенов, VPN-ссылок и email.
Тексты разговоров из `/api/journal` не сохраняются, остаётся только их количество.

## active.sh — активные проверки (меняют состояние, только Мини)

    scripts/verify/active.sh 192.168.1.47 [--out DIR] [--skip vpn,ai,music,timer]

Отказывается работать с любой колонкой, кроме Мини. Сначала снижает громкость до 15% (не выше 20%),
затем: таймер на 10 минут (создать и удалить), текстовый запрос ассистенту без озвучки (`/api/say`,
ждёт ответ «4»), включение и остановка музыки, переключение VPN на соседний узел того же транспорта
с повторным запросом к ассистенту через него. В конце возвращает громкость, узел VPN и состояние
плеера и проверяет, что `instance_id` не изменился. Запросы к ассистенту тратят лимиты ИИ.
Пишет `active.json` и `active-summary.txt`. Код выхода 0 — всё PASS.
