# Torrent Media Manager (v1.2.2)

Веб-приложение для автоматизации загрузок через qBittorrent, глубокого анализа аудио/субтитров и распределения медиатеки по структуре папок Plex, Jellyfin и Emby.

---

## 🌟 Основные возможности

- **Поддержка Magnet-ссылок и `.torrent` файлов**:
  - Встроенный чистый Python bencode-парсер с автоматическим вычислением SHA-1 `info_hash`.
  - Поддержка кодировок UTF-8 и CP1251 для отечественных трекеров.
  - Сопоставление по BTIH (hex или base32). Чистые v2 magnet без BTIH не поддерживаются.
- **Инспекция контейнеров (`mkvmerge -J`)**:
  - Полный анализ внутренних дорожек видео: кодеки (AC3, DTS, TrueHD, FLAC, AAC), раскладка каналов (2.0, 5.1, 7.1), битрейт, язык по стандарту ISO и теги.
- **Mux Studio (Интерактивная склейка)**:
  - Выборочное сохранение и удаление внутренних дорожек видео.
  - Подключение внешних аудиодорожек и субтитров из папки релиза.
  - Настройка порядка дорожек (reordering).
  - Установка флагов по умолчанию (`default`) и форсированных субтитров (`forced`).
  - Компенсация задержки звука (`--sync delay ms`).
  - Неблокирующий фоновый воркер с отображением процента склейки в реальном времени.
- **Real-Time мониторинг (Server-Sent Events)**:
  - Потоковое обновление скоростей, прогресса загрузки и дискового пространства без постоянных опросов (polling).
- **Автоматический импорт и сортировка**:
  - Раскладка по директориям: Фильмы (`Films`), Сериалы (`Serials`), Аниме (`Anime`), Мультфильмы (`Mults`).
  - Форматирование имен по стандартам Plex/Jellyfin (`Show (Year) - S01E01 - Title.mkv`).
- **Контроль дискового пространства (Space Guard)**:
  - Проверка доступного места с учетом qBittorrent preallocation и активных загрузок.
  - Автоматическая очередь `queued_space` при нехватке места.
- **Архитектурная надежность**:
  - База данных SQLite в режиме **WAL** (Write-Ahead Logging).
  - Постоянный журнал истории завершенных импортов (`import_history`).
  - Пул постоянных соединений с qBittorrent API.

---

## 🏗️ Архитектура

```
                ┌───────────────────────────────────┐
                │   Web UI (Modern Glassmorphism)   │
                │   - Drag & Drop .torrent / Magnet │
                │   - TMDB Cards & Metadata         │
                │   - Mux Studio (Track Matrix)     │
                │   - Live Progress & SSE Stream    │
                └─────────────────┬─────────────────┘
                                  │ HTTP / SSE
                                  ▼
                ┌───────────────────────────────────┐
                │        FastAPI Core (v1.2.2)      │
                │   - Bencode Torrent Parser        │
                │   - MediaInspector (mkvmerge -J)  │
                │   - Async Mux Worker + Tracker    │
                │   - Space Manager & Scheduler     │
                └─────┬──────────────┬────────────┬─┘
                      │              │            │
       ┌──────────────┴──┐    ┌──────┴──────┐   ┌─┴────────────────┐
       │   qBittorrent   │    │  mkvmerge   │   │   SQLite (WAL)   │
       │   (Pool Session)│    │ (Async CLI) │   │ (Jobs & History) │
       └─────────────────┘    └─────────────┘   └──────────────────┘
```

---

## Импорт и восстановление в 1.2.2

1. Добавьте `.torrent` или magnet. Файл добавляется остановленным. Для magnet приложение запрашивает `MetadataReceived` у поддерживаемого Web API и отдельно проверяет остановку на сервере. На старом клиенте между получением метаданных и опросом возможна загрузка данных. Если это недопустимо, используйте `.torrent`.
2. При выборочной загрузке дождитесь `waiting_files`. Сервер сверяет приоритеты по ID; невыбранные данные сохраняются. `queued_space` означает ожидание места или подтверждения старта. Удаление задачи не удаляет раздачу. Для удаления данных через `DELETE /api/torrents/{hash}?delete_files=true` требуется JSON-массив актуальных имён файлов; интерфейс запрашивает подтверждение.
3. Для ручной проверки включите «Проверить план импорта». При неоднозначных сериях, нескольких видео фильма или конфликте с медиатекой появится `import_review`. Выберите один файл фильма либо отредактируйте серии, исключите лишние и нажмите «Сохранить и пересчитать», затем «Подтвердить импорт». Устаревшая ревизия отклоняется с 409. Замены существующего файла нет: выберите другое имя или разберите конфликт вручную.
4. Для сериала с внешними дорожками откройте Mux Studio. Проверьте сопоставление серий и флаги. При разном составе внутренних дорожек разделите релиз на однородные части либо пропустите склейку. Каждая попытка использует `Result/<id>`; при неудаче предыдущий результат остаётся доступным. Перед подтверждением проверьте именно показанный каталог. После успешного импорта рабочий staging с результатами очищается.
5. `queued_media` означает ожидание места для staging или импорта. Для mux при нехватке места освободите диск и повторите запуск. `retry_pending` означает отложенный повтор, `error` требует проверки причины. «Остановить после файла» сохраняет уже опубликованные файлы. «Повторить» продолжает по журналу. При ошибке добавления проверьте наличие раздачи в qBit: повтор не отправляет исходный `.torrent` заново.

SQLite хранит план, состояние каждого файла и очередь очистки. При перезапуске приложение сверяет опубликованные файлы и завершает операцию одной записью истории. Неоднозначный старый импорт без плана остаётся в `error`. После аварии во время копирования могут остаться временные каталоги `.import-*` или незарегистрированный staging. Сверьте их с активными задачами перед ручной уборкой. Удаление задачи отменяет продолжение, но не откатывает опубликованные файлы.

Для раздачи с сидированием используйте `IMPORT_MODE=copy` и `DELETE_SOURCE_AFTER_IMPORT=false`. В режиме `move` прямой импорт удаляет исходный файл после фиксации истории и проверки копии; при совпадении с ранее существовавшей целью исходник сохраняется. В `hardlink` обе ссылки разделяют данные и права. При работе через staging исходные файлы qBit остаются на месте. Для публикации без замены файловая система должна поддерживать жёсткие ссылки или Linux `renameat2(RENAME_NOREPLACE)`.

## Установка и обновление (Linux, Podman Quadlet)

Нужны Bash, Git, Podman с Quadlet, systemd, `flock`, curl, Python 3 и настроенный Web UI qBittorrent. Скрипт не устанавливает пакеты и не меняет SELinux. Проверьте монтирование `/mnt/dlc_data/torrents` и `/mnt/main_data/Media`, доступ пользователя контейнера к файлам и права записи в медиатеку. Пути qBit должны совпадать с путями внутри контейнера. Оба каталога должны существовать до установки; проверка каталога не подтверждает наличие нужного тома.

**Только один процесс приложения на одну БД.** Quadlet использует сеть хоста и порт 8000. Ограничьте доступ доверенной сетью: у API нет собственной авторизации. `podman-compose.yml` использует те же медиакаталоги и порт, поэтому не подходит для изолированных тестов на рабочем сервере.

### Новая системная установка

```bash
sudo git clone https://github.com/Phoenix1302/torrent-media-manager.git /opt/tmm-src
cd /opt/tmm-src
sudo install -d /opt/torrent-media-manager
sudo install -m 600 .env.example /opt/torrent-media-manager/.env  # только для новой установки
sudoedit /opt/torrent-media-manager/.env
sudo bash deploy.sh install
curl -fsS http://127.0.0.1:8000/api/health/ready
```

Укажите свой пароль qBit, `PUID`, `PGID` и один дополнительный `SUPPLEMENTARY_GIDS`. Существующие `.env` и `data` остаются в `TMM_HOME` (по умолчанию `/opt/torrent-media-manager`), образ собирается из каталога скрипта. Для стандартного `DB_PATH=/app/data/app.db` база, WAL и SHM попадают в резервную копию. При внешней БД сохраните её отдельно.

**Rootless:** используйте checkout своего пользователя, задайте доступный `export TMM_HOME="$HOME/.local/share/torrent-media-manager"`, подготовьте `$TMM_HOME/.env` и запускайте `bash deploy.sh` без sudo. `PUID` и `PGID` должны совпадать с `id -u` и `id -g`. Нужен runtime с поддержкой `keep-groups` (crun). Для работы после выхода настройте `loginctl enable-linger` для этого пользователя. Используется `~/.config/containers/systemd` и `default.target`; в системном режиме — `/etc/containers/systemd` и `multi-user.target`. Не меняйте режим установки при обновлении.

### Переход с 1.2.0/1.2.1 и конфликт `deploy.sh`

В старом checkout выполните от имени его владельца:

```bash
git status --short
git diff HEAD --summary
git diff HEAD -- deploy.sh data/.gitkeep
```

Если эти два файла изменены, сохраните правки только для них: `git stash push -m "server-before-v1.2.2" -- deploy.sh data/.gitkeep`. Содержательные правки разберите отдельно; не применяйте старый скрипт поверх нового. Сохраните независимую копию `.env` и `data` при остановленном сервисе. После публикации версии выполните `git pull --ff-only origin main`, `bash deploy.sh check` и `sudo bash deploy.sh install` для системной установки. Убедитесь, что `check` показывает ожидаемую версию. `chmod +x deploy.sh` не нужен.

### Управление из каталога исходников

```bash
sudo bash deploy.sh update    # для системной установки с checkout, принадлежащим root
sudo bash deploy.sh status
sudo bash deploy.sh logs
sudo bash deploy.sh backup
sudo bash deploy.sh rollback /путь/к/резервной-копии
```

`update` проверяет отслеживаемые изменения и делает fast-forward `main`. Если Git и сервис работают от разных пользователей, обновляйте Git владельцем checkout и запускайте `install` отдельно. Доступны также `stop` и `restart`.

Перед остановкой старого сервиса скрипт собирает и проверяет кандидат. При остановленном сервисе сохраняет `.env`, `data`, установленный unit и локальный тег прежнего образа. Каталог `TMM_BACKUPS` по умолчанию — `/opt/backups/torrent-media-manager` или `~/.local/state/torrent-media-manager/backups`. Не удаляйте соответствующий тег Podman. При сбое старта или несовпадении версии `/api/health` скрипт пытается восстановить предыдущую установку и возвращает ошибку. `rollback` без аргумента использует последнюю копию с unit, включая ручную `backup`. На первой установке предыдущего unit нет. Откат возвращает состояние БД, но не отменяет операции в медиатеке, qBit или Git. До следующего запуска сверьте файлы и историю.

Интерфейс: `http://localhost:8000/`. `/api/health` проверяет процесс и версию. `/api/health/ready` отдельно показывает схему БД, число отложенных очисток, диски, Web API qBit и наличие ключа TMDB. HTTP 503 означает, что одна из обязательных проверок не прошла. Отсутствие ключа TMDB не мешает ручному вводу.

---

## 🧪 Тестирование

Проект содержит автоматизированные тесты, охватывающие bencode-парсер, SQLite WAL, клиент qBittorrent, инспектор медиа и генератор команд mkvmerge.

Запуск тестового набора внутри Podman:
```bash
podman build --target test -t localhost/tmm-check:1.2.2 -f Containerfile .
podman run --rm --network none localhost/tmm-check:1.2.2
podman build -t localhost/tmm-runtime -f Containerfile .
podman run --rm -i --network none localhost/tmm-runtime python - < integration/runtime.py
podman build --pull=never -t localhost/tmm-integration:1.2.2 -f integration/Containerfile integration
test_image=localhost/tmm-integration:1.2.2
podman run --rm --network none -v "$PWD:/src:ro" -w /src/app "$test_image" python ../integration/smoke.py
podman run --rm --network none -v "$PWD:/src:ro" -w /src/app "$test_image" python ../integration/crash.py
podman run --rm --network none -v "$PWD:/src:ro" -w /src "$test_image" python integration/migration.py
podman run --rm --network none -v "$PWD:/src:ro" -w /src "$test_image" bash integration/deploy-test.sh
```

Для миграционного теста нужен локальный тег `v1.2.1`. `deploy-test.sh` использует временный Git-репозиторий и имитацию сервисных команд; для системной ветки добавьте `--user 0` в `podman run`. Результаты и ограничения — в [AUDIT.md](AUDIT.md).

---

## ⚙️ Переменные конфигурации (.env)

| Переменная | Описание | Значение по умолчанию |
| :--- | :--- | :--- |
| `QBITTORRENT_HOST` | Адрес Web UI qBittorrent | `http://127.0.0.1:8080` |
| `QBITTORRENT_USER` | Логин qBittorrent | `admin` |
| `QBITTORRENT_PASS` | Пароль qBittorrent | `adminadmin` |
| `TMDB_API_KEY` | API-ключ themoviedb.org | — |
| `MOVIES_PATH` | Каталог для фильмов | `/mnt/main_data/Media/Video/Films` |
| `TV_PATH` | Каталог для сериалов | `/mnt/main_data/Media/Video/Serials` |
| `ANIME_PATH` | Каталог для аниме | `/mnt/main_data/Media/Video/Anime` |
| `CARTOONS_PATH` | Каталог для мультфильмов | `/mnt/main_data/Media/Video/Mults` |
| `STAGING_PATH` | Временный каталог для сборки | `/mnt/main_data/Media/InComplete` |
| `DOWNLOAD_DISK_PATH` | Точка монтирования диска загрузок | `/mnt/dlc_data/torrents` |
| `MIN_FREE_DLC_SPACE_GB`| Минимальный порог свободного места | `20` |
| `IMPORT_MODE` | Режим переноса (`copy`, `move`, `hardlink`) | `copy` |
| `DELETE_SOURCE_AFTER_IMPORT` | Очистка прямого источника после копирования | `false` |
| `QBIT_PREALLOCATE_DISK_SPACE` | Учитывать выделенные блоки, не меняя настройки qBit | `true` |
| `MIN_FREE_MEDIA_SPACE_GB` | Резерв медиатеки, ГиБ | `20` |
| `AUTO_IMPORT_INTERVAL_SECONDS` | Период обработки очереди, с | `60` |
| `JOB_RETRY_LIMIT` | Число автоповторов временной ошибки | `3` |
| `JOB_RETRY_DELAY_SECONDS` | Начальная задержка с удвоением, с | `60` |
| `STAGING_CLEANUP_RETRY_SECONDS` | Задержка до повторной очистки, с | `300` |
| `MUX_MAX_PARALLEL` | Число одновременно выполняемых задач mux | `1` |
| `MUX_TIMEOUT_SECONDS` | Тайм-аут mkvmerge на один выходной файл, с | `21600` |
| `SSE_INTERVAL_SECONDS` | Интервал общих снимков в интерфейсе, с | `2` |
