#!/usr/bin/env python3
"""Получение VK audio token через VKpyMusic с диагностикой ошибок.

Запуск: ./venv/bin/python vk_auth.py
Логин, пароль и коды вводятся только в терминале VPS.
"""
import getpass
import logging
import sys
import traceback

from vkpymusic import TokenReceiver


def on_captcha(url: str) -> str:
    print("\nVK запросил CAPTCHA.")
    print("Открываю страницу CAPTCHA через Selenium/Chrome.")
    print("URL:", url)
    try:
        from vkpymusic.utils.captcha.captcha_handler import handle_captcha_selenium
        token = handle_captcha_selenium(url)
        if not token:
            raise RuntimeError("VK CAPTCHA handler вернул пустой success_token")
        return token
    except Exception:
        print("\nНе удалось автоматически пройти CAPTCHA. Полная ошибка:")
        traceback.print_exc()
        raise


def on_2fa() -> str:
    return input("Код подтверждения VK (SMS/приложение): ").strip()


def on_invalid_client() -> None:
    print("VK отклонил логин/пароль: проверь логин, пароль и способ входа.")


def on_critical_error(error) -> None:
    print("\nVKpyMusic сообщил критическую ошибку:")
    details = getattr(error, "details", None)
    if details is not None:
        print(repr(details))
    else:
        print(repr(error))


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logger = logging.getLogger("vk-token-receiver")

    login = input("VK login (телефон с кодом страны или email): ").strip()
    if not login:
        print("Логин не указан.", file=sys.stderr)
        return 2

    password = getpass.getpass("VK password: ")
    receiver = TokenReceiver(login=login, password=password, logger=logger)

    try:
        success = receiver.auth(
            on_captcha=on_captcha,
            on_2fa=on_2fa,
            on_invalid_client=on_invalid_client,
            on_critical_error=on_critical_error,
        )
    except KeyboardInterrupt:
        print("\nАвторизация прервана.")
        return 130
    except Exception:
        print("\nИсключение во время авторизации:")
        traceback.print_exc()
        return 1

    if not success:
        print("\nАвторизация не завершилась. Выше должна быть конкретная причина VK.")
        return 1

    # get_token() itself logs the token at INFO in this library; suppress that
    # one internal log line while still returning the token to this process.
    logger.setLevel(logging.WARNING)
    token = receiver.get_token()
    user_agent = receiver.client.user_agent
    if not token:
        print("VK вернул успех, но токен отсутствует.", file=sys.stderr)
        return 1

    print("\nДобавь эти две строки в /root/ymusic_bot/.env.")
    print("Не публикуй их и не отправляй в чат:")
    print("VK_ACCESS_TOKEN=" + token)
    print("VK_USER_AGENT=" + user_agent)
    print("\nПосле сохранения перезапусти ymusic-bot.service.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
