# Развёртывание отдельного MP3ier Website

## Изоляция

- Telegram Mini App остаётся на текущем URL и продолжает использовать существующую конфигурацию.
- Новый сайт раздаётся из каталога `website/` как отдельный сайт (отдельный hostname / server block).
- Не добавляйте `website/` в существующий location `/music` и не меняйте URL Mini App.
- Backend/API остаётся текущим приложением на `127.0.0.1:8091`.

## Nginx server block template

Перед применением замените `NEW_HOSTNAME` на выбранный отдельный hostname и настройте TLS-сертификат. Этот шаблон не меняет действующий server block:

```nginx
server {
    listen 80;
    server_name NEW_HOSTNAME;

    root /var/www/mp3ier-website;
    index index.html;

    location /api/ {
        proxy_pass http://127.0.0.1:8091;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }

    location / {
        try_files $uri $uri/ =404;
    }

    location ~* \\.(css|js|svg|png|jpg|webp|woff2)$ {
        expires 7d;
        add_header Cache-Control "public, max-age=604800";
        try_files $uri =404;
    }
}
```

## Файлы

Скопируйте содержимое каталога `website/` в `/var/www/mp3ier-website/`. Проверьте права чтения для пользователя Nginx.

## Проверки до включения DNS / TLS

1. Убедиться, что backend слушает `127.0.0.1:8091`.
2. Проверить `nginx -t` до reload.
3. Открыть новый hostname и проверить загрузку CSS, JS и логотипа.
4. Проверить Telegram login: cookie устанавливается на новом hostname, API проксируется на тот же hostname.
5. Проверить поиск, браузерный stream `/api/stream/{id}`, подготовку MP3 и `/api/file/{token}`.
6. Проверить logout и истечение сессии.

## Важные настройки backend

Сессионная cookie выставляется с `Path=/`, `HttpOnly`, `SameSite=Lax` и `Secure` при HTTPS. Так как браузер обращается к API через тот же новый hostname, отдельный CORS для фронтенда не нужен. Убедитесь, что reverse proxy передаёт `X-Forwarded-Proto`.

## До публичного запуска

- Указать отдельный hostname.
- Заполнить юридические сведения и контакт оператора в `privacy.html` и `terms.html`.
- Проверить, что Telegram deep-link login и доменные ограничения бота допускают новый hostname.
- Проверить доступность источников и права на распространение материалов.
