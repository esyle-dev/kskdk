# Развёртывание MP3ier на https://airis-cm.ru/music

## Целевая схема

Новый standalone-сайт заменяет прежнюю страницу Mini App по адресу `/music`.
Файлы сайта размещаются в `/var/www/music/`, а существующий backend MP3ier продолжает работать на `127.0.0.1:8091`.

- `/music/` — статический сайт из каталога `/var/www/music/`.
- `/music/api/*` — проксирование к существующему backend `127.0.0.1:8091/api/*`.
- `/music` — перенаправление на `/music/`.
- Остальные URL и сервисы домена не меняются.

## Nginx location

В существующем HTTPS server block для `airis-cm.ru` заменить прежний обработчик `/music` на эти location. Не добавлять второй конфликтующий location с тем же префиксом. Сначала сохранить копию текущего конфига.

```nginx
location = /music {
    return 301 /music/;
}

location ^~ /music/api/ {
    proxy_pass http://127.0.0.1:8091/api/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;
}

location ^~ /music/ {
    root /var/www;
    try_files $uri $uri/ =404;
}
```

Важно: `proxy_pass` с завершающим слешем преобразует `/music/api/search` в backend-путь `/api/search`.

## Развёртывание файлов

Скопировать всё содержимое каталога `website/` в `/var/www/music/` 

Команды после загрузки архива сайта:

```bash
sudo mkdir -p /var/www/music
sudo cp -a /path/to/website/. /var/www/music/
sudo chown -R www-data:www-data /var/www/music
sudo nginx -t
sudo systemctl reload nginx
```

## Проверки

```bash
curl -I https://airis-cm.ru/music/
curl -I https://airis-cm.ru/music/site.css
curl -I https://airis-cm.ru/music/site.js
curl -i https://airis-cm.ru/music/api/me
```

Ожидаемо: HTML/CSS/JS возвращают 200; API без сессии может вернуть 401 или другой штатный JSON-ответ, но не HTML 404.

После включения проверить Telegram login, поиск, stream, MP3 download, trending, lyrics, Wave, избранное, плейлисты, обложки и историю прослушивания.

## Важные ограничения

- Telegram login должен разрешать домен `airis-cm.ru` и работать через HTTPS.
- Backend должен выставлять cookie, подходящую для HTTPS и пути `/` либо `/music`. Текущая cookie с `Path=/` подходит.
- Проверить реальный callback/deep-link flow в браузере после выкладки.
- Сохранить резервную копию прежнего location и статических файлов до переключения.
