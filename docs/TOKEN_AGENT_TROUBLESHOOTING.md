# Token-Agent: диагностика и восстановление

Runbook для случая «метролог логинится в ЛК АРШИН, а токен на сервер не приходит».
Рассчитан на удалённую сессию в понедельник, но первые шаги можно пройти заранее.

## 1. Как устроена цепочка

```
Chrome / Яндекс.Браузер
  └─ расширение ARSHIN Token Relay
       ├─ content.js: на fgis.gost.ru ищет JWT в localStorage['u'].token
       └─ background.js: POST http://127.0.0.1:8003/token/callback
            ↓
token-agent/server.py (Windows, чёрное окно run.cmd)
  └─ пишет JSON в папку Synology Drive:
       C:\Users\<user>\SynologyDrive\...\tokens\jwt-arshin-token.json
            ↓
Synology Drive Client → NAS → Synology Drive Client на mkair-server-tmn
  └─ /home/mflkee/SynologyDrive/tokens/jwt-arshin-token.json
            ↓
Docker metroCheck_backend
  └─ /shared/tokens/jwt-arshin-token.json
       ├─ читает при запросе к ЛК
       ├─ переименовывает в jwt-arshin-token.json.used
       └─ /health → systems.arshin_token
```

**Критично:** backend ждёт именно `jwt-arshin-token.json`. Имя
`arshin-token.json` (старый пакет до 14.07.2026) сервер не увидит.
После успешного чтения файл исчезает — это нормально, появляется `.used`.

## 2. Быстрая триажка (5 минут)

> **Перед началом:** попросите метролога заново войти в ЛК АРШИН
> (или нажать «Отправить тестовый токен» в popup). Без свежей попытки
> в логе не будет `POST`, и нельзя отличить «расширение сломано»
> от «ещё не логинились».

### Шаг 1. Агент запущен?

На ПК метролога открыть:

```
http://127.0.0.1:8003/health
```

Ожидаемо:

```json
{
  "status": "ok",
  "has_token": true,
  "token_file": "C:/Users/.../SynologyDrive/.../tokens/jwt-arshin-token.json",
  "token_file_exists": true,
  "token_updated_at": 1785393941
}
```

- Страница не открывается → агент не запущен / порт занят / другой порт.
- `token_file` отличается от пути в `.env` → агент читает другой `.env`.
- `has_token=false` → агент ещё не получал токен от расширения.

### Шаг 2. Расширение живо?

Открыть popup расширения (иконка ARSHIN на панели браузера):

- статус агента: **OK**;
- нажать **«Сканировать localStorage страницы»**;
- в статусе появится список ключей;
- если ключа `u` нет — АРШИН сменил способ хранения токена,
  нужен разбор storage (см. раздел 5).

Проверить, что расширение включено: `chrome://extensions/`
(режим разработчика → ARSHIN Token Relay → переключатель включён).

### Шаг 3. Что говорит лог агента?

На ПК метролога в папке `token-agent`:

```cmd
type token-agent.log
```

Ищем:

| В логе есть | Вывод |
|-------------|-------|
| `Запуск token-agent`, `Сервер запущен` | агент работает |
| `POST /token/callback` | расширение отправляет токен |
| `Токен записан` | агент пишет файл |
| `ERROR`, `Traceback` | проблема записи/пути |
| нет ни одного `POST` | расширение не отправляет — идём в раздел 4 |

### Шаг 4. Файл и Synology

На ПК:

```cmd
dir "C:\Users\<user>\SynologyDrive\...\tokens"
```

- файл `jwt-arshin-token.json` есть и свежий (mtime = только что);
- Synology Drive Client запущен, папка с зелёной галочкой;
- нет `arshin-token.json` (старое имя).

Проверка синхронизации пробным файлом:

```cmd
echo test > "C:\Users\<user>\SynologyDrive\...\tokens\_sync_probe.txt"
```

Через 30–60 секунд на сервере:

```bash
ssh mkair-server-tmn 'ls -la ~/SynologyDrive/tokens/_sync_probe.txt'
```

Нет файла → Synology не синхронизирует папку (пауза, неверная папка,
исключение, клиент не запущен).

### Шаг 5. Сервер видит токен?

```bash
ssh mkair-server-tmn 'bash ~/apps/metroCheck/token-agent/diagnostics/check_server.sh'
```

Или вручную:

```bash
ssh mkair-server-tmn 'ls -la ~/SynologyDrive/tokens/'
ssh mkair-server-tmn 'docker exec metroCheck_backend ls -la /shared/tokens/'
ssh mkair-server-tmn 'curl -s http://localhost:8002/health | python3 -m json.tool'
```

В `/health` смотрим:

- `systems.arshin_token.status` — `ok` / `expired` / `waiting`;
- `systems.token_agent.status` — `ok` / `waiting`;
- `systems.current_job.phase` — если `wait_token`, job ждёт токен.

## 3. Автоматическая диагностика

На ПК метролога:

```cmd
token-agent\diagnostics\diagnose.cmd
```

Скрипт проверит конфиг, агент, файл, лог, расширение во всех профилях
Chrome/Edge/Yandex/Brave, Synology и сеть. В конце — раздел «ВЫВОДЫ»
с вероятными причинами. Отчёт сохраняется в `diagnostics\diagnostic-report-*.txt`.

Подробнее: `token-agent/diagnostics/README.md`.

## 4. Расширение не отправляет токен

Признак: в логе агента нет `POST /token/callback`, при этом агент запущен.

Проверять по порядку:

1. **Тот ли браузер.** Расширение могло быть установлено в Chrome,
   а логинится метролог в Яндекс.Браузере (или наоборот).
2. **Тот ли профиль.** В Chrome несколько профилей; расширение включено
   только в одном. Popup проверять в том профиле, где выполнен вход.
3. **Расширение включено.** `chrome://extensions/` → переключатель.
   После обновления Chrome распакованное расширение иногда отключается.
4. **Папка расширения не перемещена.** Если папку `chrome-extension`
   перенесли/удалили, Chrome пишет ошибку — перезагрузить распакованное.
5. **Страница ЛК.** Открыт ли именно `https://fgis.gost.ru/...`?
   Content script работает только на этом домене.
6. **АРШИН сменил storage.** Открыть DevTools (F12) на странице ЛК →
   Application → Local Storage / Session Storage. Искать JWT
   (значение начинается с `eyJ`). Если ключ не `u` или токен лежит
   в `sessionStorage`/IndexedDB — расширение нужно обновить.
7. **Токен в iframe.** Если ЛК открывается во фрейме, content script
   должен работать во всех фреймах (`all_frames: true`).

### Если расширение установлено и включено, но POST всё равно нет

- **Service worker не запускался.** `chrome://extensions/` → у расширения
  ссылка **«service worker»** → Inspect. В консоли должны быть логи
  `[ARSHIN]`. Если консоль пустая — content script не внедрился
  (не тот домен/профиль/страница).
- **Content script не видит страницу.** DevTools → Sources → Content scripts;
  проверить, что скрипт есть на вкладке ЛК. Если ЛК в iframe — нужен
  `all_frames: true`.
- **Private Network Access (Chrome).** Запрос с публичного сайта на
  `http://127.0.0.1` может блокироваться новыми версиями Chrome.
  Проверить в DevTools → Network: запрос к `127.0.0.1:8003` есть?
  Если blocked by PNA — добавить в ответ агента заголовок
  `Access-Control-Allow-Private-Network: true` (и перезапустить агент).
- **Токен уже помечен как отправленный.** Фоновый скрипт помнит
  отправленные токены (`knownTokens`). Если агент/файл перезапускали,
  перезагрузите расширение на `chrome://extensions/` (сбросит память)
  и отправьте токен из popup вручную.

### Проверка на фейковой странице (изолирует АРШИН)

Если непонятно, кто виноват — расширение или реальный ЛК АРШИН:

1. Запустить агент: `token-agent\run.cmd`.
2. Запустить фейковую страницу: `token-agent\run_fake_page.cmd`.
3. Открыть в том же браузере: `http://127.0.0.1:8080/fake-arshin.html`.
4. Расширение должно само отправить тестовый токен; в окне агента
   появится `POST /token/callback` и `Токен записан`.
5. Проверить файл в папке `tokens` (или на сервере после синхронизации).

- Токен дошёл → расширение и агент исправны, проблема в реальном ЛК
  (ключ storage, домен, iframe).
- Токен не дошёл → проблема в расширении/агенте, АРШИН ни при чём.

### Ручной обходной путь

В popup расширения есть поле для JWT и кнопка **«Отправить вручную»**.
Если автоматический захват сломан, можно вставить токен из DevTools
и сохранить его агенту. Это позволяет завершить проверку, пока чиним
автозахват.

Если и агент недоступен, можно положить файл токена вручную
в синхронизируемую папку (PowerShell, без BOM):

```powershell
$token = Read-Host "Вставьте JWT из localStorage"
$path = "C:\Users\<user>\SynologyDrive\...\tokens\jwt-arshin-token.json"
$json = @{
    token      = $token
    updated_at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    expires_in = 3600
    source     = "manual"
} | ConvertTo-Json
$utf8 = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($path, $json, $utf8)
```

После этого Synology доставит файл на сервер; backend прочитает его
и переименует в `.used`.

## 5. АРШИН сменил ключ хранения токена

В старом пакете token-agent (июль 2026, расширение v1.1.0) `content.js`
уже умел перебирать ключи `u`, `user`, `profile`, `auth`, `token`,
`accessToken`, `arshin_token` и искать JWT в любом значении
localStorage/sessionStorage. В текущей версии репозитория осталась
только проверка `localStorage.u.token`.

По версии расширения можно понять, какой `content.js` установлен:

- **v1.0.0 «Minimal ARSHIN Token Relay»** — читает только
  `localStorage['u'].token` (старая версия репозитория);
- **v1.1.0 «ARSHIN Token Relay»** — перебирает ключи `u`, `user`, `profile`,
  `auth`, `token`, `accessToken`, `arshin_token`, а также `sessionStorage`
  (старый пакет июля 2026);
- **v1.2.0 «ARSHIN Token Relay (webRequest)»** — перехватывает заголовок
  `Authorization: Bearer ...` у запросов к `fgis.gost.ru` через
  `chrome.webRequest`, плюс резервный поиск JWT в `Cookie`. Это актуальная
  версия: живой токен АРШИН больше не лежит в `localStorage`.

Если диагностика показала, что ключа `u` нет:

1. Открыть DevTools на странице ЛК → Application → Storage.
2. Найти ключ, в значении которого есть JWT (`eyJ...`).
3. Сопоставить с текущим `content.js`.
4. Обновить расширение (универсальный поиск + `all_frames`) и перезагрузить
   его в `chrome://extensions/`.

Быстрый поиск ключей в консоли DevTools (F12 → Console) на странице ЛК:

```js
for (const store of [localStorage, sessionStorage]) {
  for (let i = 0; i < store.length; i++) {
    const key = store.key(i);
    const value = store.getItem(key) || '';
    if (value.includes('eyJ')) {
      console.log(store === localStorage ? 'localStorage' : 'sessionStorage',
        key, value.slice(0, 120));
    }
  }
}
```

В сообщение нам достаточно прислать **имена ключей** и первые 20–30 символов
значения; полностью токен пересылать не нужно.

Важно: в `sessionStorage.history` могут лежать JWT из URL редиректов после
входа. Они обычно **уже просрочены** и для backend не подходят. Для ручной
вставки нужен свежий токен из Network → Headers → Request Headers →
`Authorization: Bearer ...`.

До обновления использовать ручную вставку токена через popup.

## 6. Агент пишет не туда / старое имя файла

Проверить `.env` в папке агента:

```env
TOKEN_FILE_PATH="C:/Users/<user>/SynologyDrive/<папка>/tokens/jwt-arshin-token.json"
TOKEN_AGENT_HOST=127.0.0.1
TOKEN_AGENT_PORT=8003
TOKEN_AGENT_LOG=token-agent.log
```

Правила:

- имя файла — **`jwt-arshin-token.json`**;
- путь — внутри папки, которую реально синхронизирует Synology Drive;
- папка `tokens` должна существовать (агент создаст её сам, если есть права);
- после правки `.env` **перезапустить** `run.cmd` (агент читает `.env`
  только при старте).

Если в системе остался старый пакет `token-agent-last` или `main.py`
с путём `arshin-token.json` — обновить его или переименовать файл.

## 7. Агент не запускается

Симптомы и лечение:

| Симптом | Причина | Решение |
|---------|---------|---------|
| `python.exe not found` | Python не в PATH | `setup.cmd`, установить Python, галочка Add to PATH |
| `Порт 127.0.0.1:8003 уже занят` | другой процесс/старый агент | `netstat -ano \| findstr :8003`, `taskkill /PID <pid> /F` |
| `Папка для токена НЕ доступна для записи` | нет прав/неверный путь | выбрать папку в Synology Drive, проверить права |
| окно сразу закрывается | ошибка старта | запустить `run.cmd` из cmd.exe, смотреть `token-agent.log` |
| агент работает, но лог пуст | лог пишется в другое место | проверить `TOKEN_AGENT_LOG`, искать `*.log` |

Проверка порта:

```cmd
netstat -ano | findstr :8003
tasklist /FI "PID eq <pid>"
```

## 8. Synology Drive

- Клиент должен быть запущен **до** входа в ЛК.
- Папка `tokens` должна быть в списке синхронизируемых (зелёная галочка).
- Синхронизация может быть на паузе («Pause syncing»).
- Если папка переименована/перемещена, клиент может создать новую,
  а старая перестанет синхронизироваться.
- Проверка пробным файлом — самый быстрый способ отличить проблему
  Synology от проблемы backend.
- На сервере клиент работает как `synology-drive.service` (user unit).
  Проверка: `systemctl --user status synology-drive.service`.

## 9. Серверная часть

Пути:

| Что | Где |
|-----|-----|
| Файл на сервере | `/home/mflkee/SynologyDrive/tokens/jwt-arshin-token.json` |
| В контейнере | `/shared/tokens/jwt-arshin-token.json` |
| Архив | `jwt-arshin-token.json.used` |
| Prod health | `http://localhost:8002/health` |
| Staging health | `http://localhost:9002/health` |

Типовые проверки:

```bash
# файл и его возраст
ssh mkair-server-tmn 'stat ~/SynologyDrive/tokens/jwt-arshin-token.json'

# видит ли контейнер
ssh mkair-server-tmn 'docker exec metroCheck_backend ls -la /shared/tokens/'

# статус токена в backend
ssh mkair-server-tmn 'curl -s http://localhost:8002/health | python3 -m json.tool'

# последние события
ssh mkair-server-tmn 'docker logs metroCheck_backend --tail 200 2>&1 | grep -i token'
```

Если файл на сервере есть, а backend пишет `waiting`:

- проверить, что путь в `.env.production` — `/shared/tokens/jwt-arshin-token.json`;
- проверить mount в `docker inspect metroCheck_backend`;
- возможно, файл уже прочитан и переименован в `.used` — тогда токен
  в памяти backend, и `arshin_token.status` должен быть `ok`.

## 10. После успешного восстановления

1. `http://127.0.0.1:8003/health` → `has_token=true`.
2. На сервере файл появился и через несколько секунд исчез (стал `.used`).
3. `/health` → `systems.arshin_token.status = ok`.
4. Job вышел из фазы `wait_token` и продолжил `lk_api` / `full_check`.
5. Проверить логи: `docker logs metroCheck_backend --tail 100 | grep -i token`.

Если токен нужен срочно, а автозахват не работает — использовать ручную
вставку JWT в popup расширения; файл и Synology доставят его на сервер.

## 11. Что собрать для разбора

- `diagnostic-report-*.txt` и `*.json` с ПК;
- `token-agent.log` (последние 50–100 строк);
- скриншот popup расширения после «Сканировать localStorage»;
- скриншот `chrome://extensions/` (видно, включено ли расширение);
- версию браузера и профиль;
- вывод `check_server.sh` с сервера;
- точное время входа в ЛК (по часам ПК и сервера — они должны совпадать).

Этого достаточно, чтобы отличить три сценария:

1. расширение не отправляет (нет POST);
2. агент не пишет (есть POST, нет файла);
3. файл не синхронизируется / backend не видит (файл есть локально, нет на сервере).
