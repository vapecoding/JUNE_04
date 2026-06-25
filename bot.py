#!/usr/bin/env python3
"""Telegram-бот для расшифровки голосовых сообщений через Deepgram.

Токены берутся из файла .env рядом со скриптом:
TGBOT=...
DEEPGRAM_API_KEY=...

Запуск: python3 bot.py
"""

import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
TELEGRAM_FILE_API = "https://api.telegram.org/file/bot{token}/{file_path}"
DEEPGRAM_LISTEN_API = "https://api.deepgram.com/v1/listen"


def load_env_value(env_path, name):
    """Читает переменную из .env. Значения токенов нигде не печатает."""
    if not os.path.exists(env_path):
        sys.exit(f"Файл не найден: {env_path}")

    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):]

            key, sep, value = line.partition("=")
            if sep and key.strip() == name:
                value = value.strip().strip('"').strip("'")
                if value:
                    return value

    sys.exit(f"В .env не найдена переменная {name} с непустым значением")


def telegram_api_call(token, method, params=None, timeout=45):
    """Вызывает метод Telegram Bot API."""
    url = TELEGRAM_API.format(token=token, method=method)
    data = urllib.parse.urlencode(params or {}).encode()

    try:
        with urllib.request.urlopen(url, data=data, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            return json.load(error)
        except Exception:
            return None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        print(f"Telegram API network error in {method}: {error}", flush=True)
        return None


def send_message(token, chat_id, text, reply_to_message_id=None):
    """Отправляет текстовое сообщение в Telegram."""
    params = {"chat_id": chat_id, "text": text}
    if reply_to_message_id is not None:
        params["reply_to_message_id"] = reply_to_message_id
    return telegram_api_call(token, "sendMessage", params)


def download_telegram_file(token, file_id):
    """Скачивает файл Telegram по file_id и возвращает байты."""
    file_response = telegram_api_call(token, "getFile", {"file_id": file_id})
    if not file_response or not file_response.get("ok"):
        description = (file_response or {}).get("description", "неизвестная ошибка")
        return None, f"Не удалось получить файл из Telegram: {description}"

    file_path = file_response.get("result", {}).get("file_path")
    if not file_path:
        return None, "Telegram не вернул путь к файлу."

    file_url = TELEGRAM_FILE_API.format(
        token=token,
        file_path=urllib.parse.quote(file_path),
    )

    try:
        with urllib.request.urlopen(file_url, timeout=60) as response:
            return response.read(), None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return None, f"Не удалось скачать файл из Telegram: {error}"


def transcribe_with_deepgram(api_key, audio_bytes, content_type):
    """Отправляет аудио/видео в Deepgram и возвращает расшифровку."""
    query = urllib.parse.urlencode({
        "model": "nova-3",
        "smart_format": "true",
        "language": "ru",
    })
    url = f"{DEEPGRAM_LISTEN_API}?{query}"
    request = urllib.request.Request(
        url,
        data=audio_bytes,
        method="POST",
        headers={
            "Authorization": f"Token {api_key}",
            "Content-Type": content_type or "application/octet-stream",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        try:
            payload = json.load(error)
        except Exception:
            payload = {}
        message = (
            payload.get("err_msg")
            or payload.get("message")
            or payload.get("description")
            or f"HTTP {error.code}"
        )
        return None, f"Deepgram вернул ошибку: {message}"
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return None, f"Не удалось связаться с Deepgram: {error}"
    except json.JSONDecodeError:
        return None, "Deepgram вернул ответ в неожиданном формате."

    try:
        transcript = (
            payload["results"]["channels"][0]["alternatives"][0]["transcript"]
        ).strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        return None, "Deepgram не вернул текст расшифровки."

    if not transcript:
        return None, "Не удалось распознать речь в сообщении."

    return transcript, None


def get_media_for_transcription(message):
    """Возвращает media-объект Telegram, который можно отправить в Deepgram."""
    if "voice" in message:
        media = message["voice"]
        return media["file_id"], media.get("mime_type", "audio/ogg")

    if "video_note" in message:
        media = message["video_note"]
        return media["file_id"], media.get("mime_type", "video/mp4")

    if "audio" in message:
        media = message["audio"]
        return media["file_id"], media.get("mime_type", "application/octet-stream")

    return None, None


def handle_message(token, deepgram_api_key, message):
    """Обрабатывает одно сообщение пользователя."""
    chat_id = message["chat"]["id"]
    message_id = message.get("message_id")
    file_id, content_type = get_media_for_transcription(message)

    if not file_id:
        send_message(
            token,
            chat_id,
            "Пришлите голосовое сообщение или кружочек, и я верну расшифровку.",
            reply_to_message_id=message_id,
        )
        return

    send_message(token, chat_id, "Расшифровываю сообщение...", message_id)

    audio_bytes, download_error = download_telegram_file(token, file_id)
    if download_error:
        send_message(token, chat_id, download_error, message_id)
        return

    transcript, transcribe_error = transcribe_with_deepgram(
        deepgram_api_key,
        audio_bytes,
        content_type,
    )
    if transcribe_error:
        send_message(token, chat_id, transcribe_error, message_id)
        return

    send_message(token, chat_id, transcript, message_id)


def main():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    token = load_env_value(env_path, "TGBOT")
    deepgram_api_key = load_env_value(env_path, "DEEPGRAM_API_KEY")

    me = telegram_api_call(token, "getMe")
    if not me or not me.get("ok"):
        desc = (me or {}).get("description", "не удалось связаться с Telegram")
        sys.exit(f"Не получилось войти по токену: {desc}")

    print(
        f"Бот запущен: @{me['result'].get('username', '?')}. "
        "Отправьте ему голосовое сообщение или кружочек. Ctrl+C - остановить."
    )

    offset = None
    while True:
        params = {"timeout": 30}
        if offset is not None:
            params["offset"] = offset

        response = telegram_api_call(token, "getUpdates", params, timeout=45)
        if not response or not response.get("ok"):
            if response:
                print(f"getUpdates error: {response}", flush=True)
            time.sleep(3)
            continue

        for update in response["result"]:
            offset = update["update_id"] + 1
            message = update.get("message") or update.get("edited_message")
            if message:
                try:
                    handle_message(token, deepgram_api_key, message)
                except Exception:
                    print("Unhandled message processing error:", flush=True)
                    traceback.print_exc()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОстановлено.")
