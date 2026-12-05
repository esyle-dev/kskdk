#!/usr/bin/env python3
"""Интерактивное получение VK audio token через VKpyMusic TokenReceiver.

Запуск: python vk_auth.py
Логин/пароль/коды вводятся только в локальном терминале и не отправляются в MP3ier.
"""
import getpass
import logging
import sys

from vkpymusic import TokenReceiver


def main() -> int:
    login = input("VK login (телефон или email): ").strip()
    if not login:
        print("Логин не указан.", file=sys.stderr)
        return 2

    password = getpass.getpass("VK password: ")
    logger = logging.getLogger("vk-token-receiver")
    logger.setLevel(logging.CRITICAL)
    logger.addHandler(logging.NullHandler())

    receiver = TokenReceiver(login=login, password=password, logger=logger)
    if not receiver.auth():
        print("VK не выдал токен. Проверь данные, 2FA или captcha.", file=sys.stderr)
        return 1

    token = receiver.get_token()
    user_agent = receiver.client.user_agent
    if not token:
        print("Токен не получен.", file=sys.stderr)
        return 1

    print("\nДобавь в /root/ymusic_bot/.env (не присылай эти значения в чат):")
    print("VK_ACCESS_TOKEN=" + token)
    print("VK_USER_AGENT=" + user_agent)
    print("\nПосле сохранения перезапусти ymusic-bot.service.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
