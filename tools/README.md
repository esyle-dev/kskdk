# YouTube search helpers

Поиск музыки в Mini App идёт через пять источников: `ytmusicapi`,
NewPipe Extractor, YouTube.js, Verome API и Invidious. Playback, скачивание и
отправка в Telegram остаются на `yt-dlp` (провайдер `youtube`).

## NewPipe Extractor (Java helper)

`newpipe/SearchCli.java` — постоянный JSON-line процесс (`--serve`) поверх
NewPipe Extractor. Скомпилированные классы лежат в `newpipe/classes/`, jar-файлы
зависимостей — в `newpipe/lib/`. Чтобы пересобрать после изменения исходника:

```bash
cd tools/newpipe
javac -encoding UTF-8 -cp 'lib/*' -d classes SearchCli.java
```

Требуется Java 17+ и `javac`.

## YouTube.js (Node helper)

`youtube_js/helper.mjs` использует `youtubei.js` и работает как постоянный
JSON-line процесс (base64-запрос + лимит через табуляцию). `node_modules` в
репозиторий не коммитится — установите зависимости на сервере:

```bash
cd tools/youtube_js
npm install --omit=dev
```

Требуется Node.js 20+.

## Verome API

Публичный деплой `https://verome-api.deno.dev` может быть недоступен.
Адрес переопределяется переменной окружения `VEROME_API_URL`; при ошибке
источник уходит в обычный cooldown, остальные источники продолжают работать.
