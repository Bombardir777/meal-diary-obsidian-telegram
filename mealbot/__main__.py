import argparse
import secrets
import sys
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from .model import Ollama, post_json
from .service import Diary, Message
from .vault import Vault


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **payload):
        try:
            response = post_json(self.base + method, payload, timeout=40)
        except HTTPError as error:
            raise OSError(f"{method}: HTTP {error.code}") from None
        if not response.get("ok"):
            raise OSError(f"{method}: ошибка Telegram {response.get('error_code')}")
        return response["result"]

    def updates(self, offset):
        return self.call("getUpdates", offset=offset, timeout=25, allowed_updates=["message"])


def private_text(update):
    message = update.get("message", {})
    sender = message.get("from", {})
    if (message.get("chat", {}).get("type") == "private"
            and isinstance(message.get("text"), str)
            and type(sender.get("id")) is int and not sender.get("is_bot")):
        return message
    return None


def identify(telegram):
    code = secrets.token_urlsafe(12)
    print(f"До истечения 2 минут отправьте боту в личном чате этот код: {code}", flush=True)
    deadline = time.monotonic() + 120
    offset = 0
    while time.monotonic() < deadline:
        for update in telegram.updates(offset):
            message = private_text(update)
            if message and secrets.compare_digest(message["text"].encode(), code.encode()):
                print(f"allowed_user_id = {message['from']['id']}")
                return
            offset = update["update_id"] + 1
    print("Код не получен. Запустите --identify ещё раз.")


def poll(telegram, diary):
    telegram.call("getMe")
    print("Бот запущен. Для остановки нажмите Ctrl+C.", flush=True)
    offset = 0
    while True:
        try:
            for update in telegram.updates(offset):
                incoming = private_text(update)
                if incoming and incoming["from"]["id"] == diary.user_id:
                    message = Message(
                        user_id=incoming["from"]["id"], chat_id=incoming["chat"]["id"],
                        message_id=incoming["message_id"], text=incoming["text"],
                        sent_at=datetime.fromtimestamp(incoming["date"], timezone.utc),
                    )
                    diary.vault.recover()
                    answer = diary.handle(message)
                    for start in range(0, len(answer), 1800):
                        telegram.call("sendMessage", chat_id=message.chat_id,
                                      text=answer[start:start + 1800])
                offset = update["update_id"] + 1
        except OSError as error:
            print(f"Временная ошибка ({type(error).__name__}). Повтор через 5 секунд.",
                  file=sys.stderr, flush=True)
            time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description="Дневник питания в Obsidian")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="создать хранилище")
    mode.add_argument("--identify", action="store_true", help="узнать свой ID через бота")
    args = parser.parse_args()
    config_path = args.config.resolve()
    if args.init and not config_path.exists():
        config = {}
    else:
        config = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))

    if not args.init:
        token = config.get("telegram_token", "")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Укажите telegram_token в локальном config.toml.")
        telegram = Telegram(token.strip())
        if args.identify:
            identify(telegram)
            return

    path = (config_path.parent / config.get("vault_path", "vault")).resolve()
    user_id = config.get("allowed_user_id", 0)
    if type(user_id) is not int or user_id < 0 or (not args.init and user_id == 0):
        raise ValueError("Укажите положительный allowed_user_id в локальном config.toml.")
    with Vault(path) as vault:
        vault.init()
        if user_id:
            vault.bind(user_id)
        if args.init:
            print(f"Хранилище готово: {path}")
            return
        model = Ollama(config.get("ollama_url", "http://127.0.0.1:11434"),
                       config.get("ollama_model", "qwen2.5:3b"))
        poll(telegram, Diary(vault, user_id, model))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Работа завершена.")
    except (OSError, ValueError, KeyError) as error:
        print(f"Ошибка запуска: {error}", file=sys.stderr)
        sys.exit(1)
