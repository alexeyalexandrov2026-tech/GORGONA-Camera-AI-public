# GORGONA: включение облачной ленты и Cloudflare Tunnel

Здесь описано, как включить и проверить облачную ленту. В исходной конфигурации она выключена.
Для действующей установки сначала согласуйте миграции и публикацию с владельцем.

## Как это устроено

```
ПК (GORGONA)                          Cloudflare                     Supabase (отдельный проект)
SQLite events ──► cloud_outbox ──► CloudSync ──HTTPS──► Worker /v1/sync ──► gorgona_node_ingest()
  (та же транзакция)   (повторы, пакеты)     (проверка и пересборка)  (SHA-256 секрета узла →
                                                                        узел; только новее)
                                                                               │ RLS
Телефон / браузер ◄──────── страница ленты (Worker) ◄── Realtime + REST ───────┘

Телефон ──► cam.example.org ──► Cloudflare Tunnel ──► cloudflared ──► 127.0.0.1:8766 (TunnelBoundary)
            (страница, вход, push, события, режимы; без видео и снимков)
                   │ туннель не подключён (530) или молчит
                   └──► Worker gorgona-relay ──► WebSocket, открытый ПК наружу по 443 ──► RelayClient
                                                                         ──► тот же 127.0.0.1:8766
```

- **Лента событий** получает метаданные о камере, типе, важности, времени, метках детектора с
  уверенностью, уровне угрозы и наличии снимка или записи. Снимки, клипы, пути Windows, номера машин,
  названия зон и текстовые описания в пакет ленты не входят. Список полей задан в
  `storage/db.py` (`_cloud_projection`), повторно проверен в Worker (`cloud/worker/src/ingest.js`) и
  ещё раз в SQL (`gorgona_ingest`).
- **Исправления и архив** используют другие каналы. При согласии владельца выбранный фрагмент
  изображения и заметка передаются через `/v1/corrections`. До следующего дня по UTC очередь
  ждёт после 8 МиБ за сутки. По достижении общих 64 МиБ на узел отправка фрагментов
  приостанавливается до решения владельца. В этом случае после освобождения места
  нужно перезапустить отправитель. Метаданные событий продолжают передаваться отдельно.
  Если включён архив Google Drive, туда отправляются завершённые материалы событий.
- **Секрет узла** хранится на ПК в `secrets/cloud-node.token`. Узел передаёт его по HTTPS
  в заголовке Authorization. Worker передаёт секрет в функции Supabase для проверки
  по сохранённому SHA-256. Для метаданных и исправлений `NODE_KEYS` в Worker позволяет
  отсеять посторонние запросы до базы. Для запасного подключения по WSS секрет проверяет
  Worker ретранслятора по обязательному списку отпечатков `NODE_KEYS`.
- **Секретного (service role) ключа Supabase нет нигде вне Supabase.** Worker и браузер используют
  только публичный (publishable) ключ; что можно прочитать или записать, решают RLS и функции.
- **Права**: владелец видит все камеры объекта, оператор — только выданные ему камеры. Из браузера
  никто ничего не меняет: ни события, ни членство, ни права.

## 1. Supabase — отдельный проект

1. Выберите отдельный проект. Для существующей базы сначала проверьте резервную копию,
   уже применённые версии и восстановление на отдельном стенде.
2. Примените **все** SQL-файлы из `cloud/supabase/migrations/` по возрастанию числового
   префикса. Для существующей базы пропускайте уже применённые файлы. Порядок этой версии
   приведён ниже. При ошибке остановитесь и выясните причину до следующего файла.

   1. `20260925002143_gorgona_metadata_mirror.sql`
   2. `20260925014000_gorgona_private_helpers.sql`
   3. `20260925030000_gorgona_node_tokens.sql`
   4. `20260925050000_gorgona_pending_members.sql`
   5. `20260925051500_gorgona_pending_private.sql`
   6. `20260928010000_gorgona_corrections.sql`
   7. `20260929010000_gorgona_event_reconcile.sql`
   8. `20261211010000_gorgona_claim_needs_confirmed_email.sql`
   9. `20261230010000_gorgona_reliable_sync.sql`

   Перед включением Worker проверьте наличие функций и счётчик отложенных приглашений
   в SQL Editor от имени администратора. Все три значения функций должны быть заполнены.
   Исправление списка камер или роли в отложенном приглашении повторяет выдачу прав
   только для подтверждённой почты.

   ```sql
   select to_regprocedure('public.gorgona_set_node_token(uuid,text)'),
          to_regprocedure('public.gorgona_node_reconcile_finish(text,uuid,bigint)'),
          to_regprocedure('public.gorgona_node_corrections(text,jsonb)');
   select count(*) as deferred_invitations from gorgona_private.gorgona_pending_members
   where failed_attempts > 0;
   ```

3. Для закрытого проекта отключите самостоятельную регистрацию в Supabase Auth
   (`Allow new users to sign up = off`). Если у владельца ещё нет аккаунта, отправьте
   приглашение через Authentication → Users → Invite user. Дождитесь подтверждения почты.
4. **Только для новой площадки** выполните запрос в SQL Editor с адресом владельца.
   При отсутствии подтверждения результат будет пустым. Повтор после успешного создания
   добавит вторую площадку.
   ```sql
   select public.gorgona_setup_site('Дом', 'owner@example.org', 'ПК GORGONA')
   where exists (select 1 from auth.users
                 where lower(email) = 'owner@example.org' and email_confirmed_at is not null);
   ```
   Сохраните `site_id` и `node_id`. На существующей площадке используйте её идентификаторы.
5. Для **уже существующего** подтверждённого аккаунта оператора без членства
   выдайте доступ к одной камере. Подставьте UUID площадки, адрес и идентификатор камеры.
   Проверяйте, что возвращена ровно одна строка. Для нового аккаунта см. раздел 6.
   ```sql
   with member as (
     insert into public.gorgona_site_members (site_id, user_id, role)
     select '<site_id>', id, 'operator' from auth.users
     where lower(email) = 'guard@example.org' and email_confirmed_at is not null
     returning site_id, user_id
   )
   insert into public.gorgona_camera_grants (site_id, user_id, camera_id)
   select site_id, user_id, 'driveway' from member returning camera_id;
   ```
6. Project Settings → API: адрес проекта и publishable key. Secret key не нужен.

## 2. Секрет узла на ПК

```
runtime\python.exe -m gorgona cloud-token
```

Команда создаёт `secrets\cloud-node.token` (если его нет) и печатает только отпечаток SHA-256.
Копируйте в SQL Editor только отпечаток для соответствующего узла.
Секрет не печатается. Во время работы он передаётся для проверки по защищённому каналу.

```sql
select public.gorgona_set_node_token('<node_id>', '<отпечаток>');
```

## 3. Cloudflare Worker

В `cloud/`:

```
npm ci
npx wrangler login
```

В `cloud/worker/wrangler.toml` заполните `SUPABASE_URL` и `SUPABASE_PUBLISHABLE_KEY`. Затем:

```
cd worker
npx wrangler deploy
npx wrangler secret put NODE_KEYS
```

`NODE_KEYS` (необязательно) — строка JSON вида `{"<отпечаток из шага 2>": "<node_id из шага 1>"}`.
Вводите её в приглашении wrangler или передавайте из файла. Из Windows PowerShell 5.1 через `|`
текст уходит с меткой BOM: Worker её снимает, но другие инструменты могут не снимать.
После развёртывания Worker доступен по адресу `https://gorgona-feed.<аккаунт>.workers.dev`.

## 4. Включение на ПК

В `config\gorgona.yaml`:

```yaml
cloud:
  enabled: true
  endpoint: https://gorgona-feed.<аккаунт>.workers.dev
```

Сначала обновите SQL, затем Worker и только потом локальный узел. После согласованного
перезапуска в панели → System появится строка «Облачная лента». События до первого включения
и созданные с отключённой лентой остаются локальными. Для осознанного разрешения выгрузки
всей сохранённой истории используйте отдельную команду владельца.

В старой версии SQLite подтверждённые записи и никогда не передававшаяся история
не разделялись. Известные задания продолжают отправляться. Если требуется полная
сверка, а режим старых событий неизвестен, локальный узел приостанавливает сверку
с сообщением `legacy history requires owner consent`. При отсутствии разрешения
сохраните локальные данные и учитывайте, что удалённая лента может быть неполной.
Команда ниже разрешает передачу **всех** оставшихся локальных событий.

```
runtime\python.exe -m gorgona cloud-backfill
```

## 5. Cloudflare Tunnel (нужен домен в Cloudflare)

cloudflared запускает и держит сам GORGONA (`tunnel.run_connector`): служба Windows и права
администратора не нужны, туннель поднимается вместе с монитором при входе в Windows.

1. `cloudflared.exe` (подписан Cloudflare) положить в `third_party\cloudflared\` установки.
2. Один раз войти (в браузере нажать Authorize для своего домена), создать туннель и DNS-имя:
   ```
   third_party\cloudflared\cloudflared.exe tunnel login
   third_party\cloudflared\cloudflared.exe tunnel create --credentials-file secrets\cloudflared-gorgona.json gorgona
   third_party\cloudflared\cloudflared.exe tunnel route dns gorgona cam.example.org
   ```
   Имя должно быть первого уровня (`cam.example.org`, не `a.b.example.org`): бесплатный
   сертификат Cloudflare покрывает только `*.example.org`.
3. `config\cloudflared.yml`: `tunnel:` (id), `credentials-file:` (путь из шага 2), ingress на
   `http://127.0.0.1:8766` с `httpHostHeader` = это имя и `http_status:404` для остального
   (образец — `cloud/tunnel/config.example.yml`). Проверка:
   `cloudflared --config config\cloudflared.yml tunnel ingress validate`.
4. В `config\gorgona.yaml`:
   ```yaml
   tunnel:
     enabled: true
     public_origin: https://cam.example.org
     run_connector: true
   ```
5. Перезапустите сервис. Строка «Cloudflare Tunnel» станет «Public route verified», только если
   запрос с этого ПК на публичный адрес вернулся через Cloudflare в этот же слушатель. Журнал
   cloudflared — `data\logs\cloudflared.log`.

## 5а. Запасной путь через порт 443 (relay)

cloudflared ходит в Cloudflare только по порту 7844. VPN с kill switch (так было 25.09 с Bright
VPN), гостевой Wi-Fi или отель пропускают только 443 — тогда туннель отвечает всем 530. Запасной
путь это обходит:

- Worker `gorgona-relay` (`cloud/relay`) стоит маршрутом перед именем панели. Запрос идёт в
  туннель как обычно. Если Cloudflare ответил 530 (у туннеля нет соединения), либо GET не получил
  ответа за 8 с, либо GET получил 502, запрос уходит в запасной путь. POST повторно не отправляется,
  если ПК мог его уже получить.
- ПК держит к Worker постоянный WebSocket по 443 (`service/relay.py`) с секретом узла; Worker
  знает только его SHA-256 (`NODE_KEYS`). Пинг раз в 15 с отвечает сама платформа, не будя объект.
- Каждый запрос ПК повторяет в **тот же** слушатель `127.0.0.1:8766` с публичным именем. Поэтому
  действуют те же правила: без видео и снимков, настройки закрыты, вход по коду.
- Ответ через запасной путь несёт заголовок `x-gorgona-path: relay`; если не подключено ни то, ни
  другое — 503 и `x-gorgona-path: none`.

Включение:

1. В cloud/relay/wrangler.toml задайте PUBLIC_HOST и маршрут для своего домена. Из каталога cloud/relay выполните `npx wrangler deploy`, затем `npx wrangler secret put NODE_KEYS` с тем же
   `{"<отпечаток>": "<node_id>"}`, что у Worker ленты. Без `NODE_KEYS` подключиться нельзя никому.
2. В `config\gorgona.yaml`:
   ```yaml
   tunnel:
     relay_url: wss://gorgona-relay.<account>.workers.dev/v1/relay/connect
   ```
3. Перезапустите сервис. Строка «Запасной путь (443)» станет «connected». Если туннель не работает,
   а запасной путь работает, строка «Cloudflare Tunnel» пишет «Public route verified through the 443
   relay».

Ограничения запасного пути: только запросы и ответы (как и в туннеле: видео, SSE и websocket
закрыты), тело запроса до 64 КБ, ответ до 16 МБ.

## 6. Доступ людей к ленте

Для **нового оператора** сначала внесите ожидающее приглашение в SQL Editor.
Для уже подтверждённого аккаунта используйте пункт 5 раздела 1. Обычный повторный
вход не гарантирует запуск обработчика подтверждения почты.

```sql
insert into gorgona_private.gorgona_pending_members (site_id, email, role, cameras)
values ('<site_id>', 'new@example.org', 'operator', '{driveway}');
```

При закрытой регистрации после внесения строки отправьте приглашение через Invite user.
Форма входа запрашивает создание аккаунта, только если это разрешено проектом.
При открытой регистрации новый пользователь может пройти этот шаг самостоятельно.
В обоих случаях права выдаются после подтверждения адреса. Проверьте членство, выданную
камеру и отсутствие строки среди отложенных приглашений.

Вход в ленту — по ссылке из письма. В Supabase → Authentication → URL Configuration адрес ленты
должен быть в Site URL и Redirect URLs, иначе ссылка из письма уведёт на `localhost:3000`.
Встроенная почта Supabase пишет только участникам организации; для остальных нужен свой SMTP.

## Push на телефон

В живой установке в `config\.env` задайте `GORGONA_VAPID_CONTACT` равным своему публичному
HTTPS-адресу или действующему `mailto:`-контакту. Используйте действующий публичный контакт отправителя.
Фиктивный адрес `mailto:gorgona@example.invalid` был отвергнут Apple с `403 BadJwtToken`.
После изменения требуется согласованный с владельцем перезапуск сервиса.

Существующий ключ из `data\vapid.json` передаётся в pywebpush как объект VAPID после разбора
PEM в памяти. Передача PEM-текста напрямую как строки приводит к ошибке десериализации.
Ключ и `data\webpush_subs.json` при исправлении сохраняются; перепривязка не нужна.

Приёмка состоит из двух отдельных проверок: push-сервис принял сообщение и владелец увидел
его на заблокированном экране. Успех отдельного тестового отправителя ещё не доказывает
доставку событий работающим сервисом: для этого нужна проверка после его обновления.

## Проверка (приёмка)

| Что | Как |
|---|---|
| Событие доходит | Пройти перед камерой; событие появляется в ленте Worker без перезагрузки страницы |
| Обрыв интернета | Отключить сеть ПК на 2–3 минуты. Строка «Облачная лента» показывает очередь, после возврата связи всё доходит |
| Разграничение | Владелец видит все камеры, оператор — только свою, чужой адрес — ничего |
| Секреты | Ответы Worker и `/config.json` не содержат секрет узла; secret key нигде не хранится |
| Tunnel | С телефона по сотовой сети: `https://cam.example.org` открывает панель; видео и снимки не открываются |
| Запасной путь | При включённом VPN на ПК (или остановленном cloudflared) панель с телефона открывается, в ответах `x-gorgona-path: relay`; видео и снимки — по-прежнему 403 |

Локально, без облака, те же цепочки проверяются так:

```
cd cloud && npm test                       (правила Worker, relay + RLS на Postgres 17 в PGlite)
runtime\python.exe scripts\cloud_e2e.py    (ПК → workerd → PostgREST-заглушка → Postgres)
runtime\python.exe scripts\relay_e2e.py    (браузер → relay в workerd → RelayClient → граница)
runtime\python.exe -m pytest tests\test_cloud_sync.py tests\test_tunnel.py tests\test_relay.py
```

## Выключение

`cloud.enabled: false` / `tunnel.enabled: false` / убрать `tunnel.relay_url` → перезапуск.
Очередь на ПК сохраняется. Worker удаляется командой `npx wrangler delete` (из `cloud/worker` или
`cloud/relay`; удаление relay снимает и его маршрут), проект Supabase — в его настройках.

## Лимиты

- Workers Free: 100 000 запросов в сутки. Узел шлёт «сердцебиение» раз в минуту (1440 в сутки)
  плюс пакеты событий — далеко от лимита. Маршрут relay добавляет по одному вызову на каждый
  запрос к панели (открытая панель опрашивает сервер раз в несколько секунд). Чтобы при
  превышении лимита панель работала через туннель напрямую, у маршрута в Cloudflare
  (Workers → Routes) должен стоять режим «fail open».
- Supabase Free: 500 МБ базы. Одно событие занимает около 0.5 КБ, после удаления на ПК остаётся
  метка удаления около 0.15 КБ. Бесплатный проект приостанавливается при долгом бездействии;
  регулярная отправка должна держать его активным — проверить по факту.
- Видео через облако этим каналом не передаётся (шаг 5 плана — отдельно, с лимитами трафика).
