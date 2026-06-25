#!/usr/bin/env python3
"""Telegram-бот: расшифровка голосовых через Deepgram + опция отправки в ChatGPT.

Токены берутся из файла .env рядом со скриптом:
TGBOT=...
DEEPGRAM_API_KEY=...
OPENAI_API_KEY=...   (необязательно; поддерживается старое имя OPENAI как fallback)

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
OPENAI_RESPONSES_API = "https://api.openai.com/v1/responses"

OPENAI_MODEL = "gpt-5.4-nano"
OPENAI_INSTRUCTIONS = (
    "Ты отвечаешь коротко и полезно на русском языке. "
    "Выполняй запрос пользователя по тексту из его голосового сообщения. "
    "Не выдумывай факты, если не уверен."
)

SHORT_MEDIA_MAX_SECONDS = 30
PENDING_TTL_SECONDS = 30 * 60
TELEGRAM_MAX_MESSAGE_LEN = 4096

# Состояние в памяти процесса: что делать с присланным медиа, когда пользователь
# нажмет кнопку. Ключ - пара (chat_id, message_id): message_id уникален только
# внутри чата. При перезапуске бота состояние теряется - это нормально для MVP.
pending_media = {}


def read_env_file(env_path):
    """Читает .env в словарь. Значения токенов нигде не печатает."""
    if not os.path.exists(env_path):
        sys.exit(f"Файл не найден: {env_path}")

    values = {}
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):]

            key, sep, value = line.partition("=")
            if sep:
                value = value.strip().strip('"').strip("'")
                if value:
                    values[key.strip()] = value
    return values


def require_env(values, name):
    """Возвращает обязательную переменную или завершает работу с понятной ошибкой."""
    value = values.get(name)
    if not value:
        sys.exit(f"В .env не найдена переменная {name} с непустым значением")
    return value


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


def split_text(text, limit):
    """Режет длинный текст на части не длиннее limit, по возможности по переносам."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def send_message(token, chat_id, text, reply_to_message_id=None, reply_markup=None):
    """Отправляет одно текстовое сообщение в Telegram."""
    params = {"chat_id": chat_id, "text": text}
    if reply_to_message_id is not None:
        params["reply_to_message_id"] = reply_to_message_id
    if reply_markup is not None:
        params["reply_markup"] = json.dumps(reply_markup)
    return telegram_api_call(token, "sendMessage", params)


def send_long_message(token, chat_id, text, reply_to_message_id=None):
    """Отправляет текст, разбивая его на части по лимиту Telegram (4096 символов)."""
    text = (text or "").strip()
    if not text:
        return
    first = True
    for chunk in split_text(text, TELEGRAM_MAX_MESSAGE_LEN):
        send_message(
            token,
            chat_id,
            chunk,
            reply_to_message_id if first else None,
        )
        first = False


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


def extract_output_text(payload):
    """Аккуратно достает текст из ответа Responses API.

    Не предполагаем, что текст лежит в первом элементе output: ищем все блоки
    типа output_text внутри сообщений модели.
    """
    direct = payload.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    parts = []
    for item in payload.get("output", []) or []:
        if item.get("type") != "message":
            continue
        for content in item.get("content", []) or []:
            if content.get("type") == "output_text":
                text = content.get("text")
                if text:
                    parts.append(text)
    return "\n".join(parts).strip()


def ask_chatgpt(api_key, transcript):
    """Отправляет текст в OpenAI Responses API и возвращает ответ модели."""
    body = json.dumps({
        "model": OPENAI_MODEL,
        "reasoning": {"effort": "low"},
        "instructions": OPENAI_INSTRUCTIONS,
        "input": transcript,
    }).encode("utf-8")
    request = urllib.request.Request(
        OPENAI_RESPONSES_API,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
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
        message = (payload.get("error") or {}).get("message") or f"HTTP {error.code}"
        print(f"OpenAI API error: HTTP {error.code}: {message}", flush=True)
        return None, "ChatGPT не ответил. Попробуйте еще раз позже."
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        print(f"OpenAI network error: {error}", flush=True)
        return None, "ChatGPT не ответил. Попробуйте еще раз позже."
    except json.JSONDecodeError:
        return None, "ChatGPT вернул ответ в неожиданном формате."

    answer = extract_output_text(payload)
    if not answer:
        return None, "ChatGPT не ответил. Попробуйте еще раз позже."
    return answer, None


def get_media_for_transcription(message):
    """Возвращает (file_id, content_type, duration) для медиа, которое можно расшифровать."""
    if "voice" in message:
        media = message["voice"]
        return media["file_id"], media.get("mime_type", "audio/ogg"), media.get("duration")

    if "video_note" in message:
        media = message["video_note"]
        return media["file_id"], media.get("mime_type", "video/mp4"), media.get("duration")

    if "audio" in message:
        media = message["audio"]
        return media["file_id"], media.get("mime_type", "application/octet-stream"), media.get("duration")

    return None, None, None


def cleanup_pending(now):
    """Удаляет записи старше TTL, чтобы словарь не рос бесконечно."""
    expired = [
        key for key, value in pending_media.items()
        if now - value["created_at"] > PENDING_TTL_SECONDS
    ]
    for key in expired:
        pending_media.pop(key, None)


def process_media(token, deepgram_api_key, openai_api_key, chat_id, reply_to_id,
                  file_id, content_type, mode):
    """Скачивает, расшифровывает и (если mode == ask_gpt) отправляет в ChatGPT."""
    send_message(token, chat_id, "Расшифровываю сообщение...", reply_to_id)

    audio_bytes, download_error = download_telegram_file(token, file_id)
    if download_error:
        send_message(token, chat_id, download_error, reply_to_id)
        return

    transcript, transcribe_error = transcribe_with_deepgram(
        deepgram_api_key,
        audio_bytes,
        content_type,
    )
    if transcribe_error:
        send_message(token, chat_id, transcribe_error, reply_to_id)
        return

    # Всегда показываем пользователю саму расшифровку.
    send_long_message(token, chat_id, transcript, reply_to_id)

    if mode != "ask_gpt":
        return

    if not openai_api_key:
        send_message(
            token,
            chat_id,
            "OpenAI API key не настроен. Сейчас могу только расшифровать сообщение.",
            reply_to_id,
        )
        return

    send_message(token, chat_id, "Отправляю в ChatGPT...", reply_to_id)
    answer, gpt_error = ask_chatgpt(openai_api_key, transcript)
    if gpt_error:
        send_message(token, chat_id, gpt_error, reply_to_id)
        return

    send_long_message(token, chat_id, answer, reply_to_id)


def handle_message(token, deepgram_api_key, openai_api_key, message):
    """Обрабатывает одно сообщение пользователя."""
    chat_id = message["chat"]["id"]
    message_id = message.get("message_id")
    file_id, content_type, duration = get_media_for_transcription(message)

    if not file_id:
        send_message(
            token,
            chat_id,
            "Пришлите голосовое сообщение или кружочек, и я верну расшифровку.",
            reply_to_message_id=message_id,
        )
        return

    # Длинное сообщение (> 30 сек) сразу уходит только на расшифровку.
    if duration is not None and duration > SHORT_MEDIA_MAX_SECONDS:
        process_media(
            token, deepgram_api_key, openai_api_key,
            chat_id, message_id, file_id, content_type, mode="transcribe",
        )
        return

    # Короткое сообщение (<= 30 сек) или без длительности: спрашиваем кнопками.
    pending_media[(chat_id, message_id)] = {
        "file_id": file_id,
        "content_type": content_type,
        "created_at": time.time(),
    }
    keyboard = {
        "inline_keyboard": [
            [{"text": "Только расшифровать", "callback_data": f"transcribe:{message_id}"}],
            [{"text": "Расшифровать и спросить ChatGPT", "callback_data": f"ask_gpt:{message_id}"}],
        ]
    }
    send_message(
        token,
        chat_id,
        "Что сделать с этим голосовым?",
        reply_to_message_id=message_id,
        reply_markup=keyboard,
    )


def handle_callback(token, deepgram_api_key, openai_api_key, callback_query):
    """Обрабатывает нажатие inline-кнопки."""
    callback_id = callback_query.get("id")
    data = callback_query.get("data", "")
    keyboard_message = callback_query.get("message") or {}
    chat_id = keyboard_message.get("chat", {}).get("id")
    keyboard_message_id = keyboard_message.get("message_id")

    # Гасим "часики" на кнопке сразу.
    if callback_id:
        telegram_api_call(token, "answerCallbackQuery", {"callback_query_id": callback_id})

    mode, _, raw_id = data.partition(":")
    if chat_id is None or not raw_id.isdigit():
        return
    original_message_id = int(raw_id)

    # Забираем запись и сразу убираем клавиатуру, чтобы повторное нажатие не
    # запускало повторную расшифровку и повторный платный вызов OpenAI.
    pending = pending_media.pop((chat_id, original_message_id), None)
    if keyboard_message_id is not None:
        telegram_api_call(
            token,
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": keyboard_message_id},
        )

    if pending is None:
        send_message(token, chat_id, "Это сообщение устарело, пришлите голосовое заново.")
        return

    process_media(
        token, deepgram_api_key, openai_api_key,
        chat_id, original_message_id, pending["file_id"], pending["content_type"],
        mode=mode,
    )


def main():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    env = read_env_file(env_path)
    token = require_env(env, "TGBOT")
    deepgram_api_key = require_env(env, "DEEPGRAM_API_KEY")
    # OpenAI-ключ необязателен: без него бот работает как расшифровщик.
    openai_api_key = env.get("OPENAI_API_KEY") or env.get("OPENAI")

    me = telegram_api_call(token, "getMe")
    if not me or not me.get("ok"):
        desc = (me or {}).get("description", "не удалось связаться с Telegram")
        sys.exit(f"Не получилось войти по токену: {desc}")

    gpt_state = "включен" if openai_api_key else "выключен (нет OpenAI-ключа)"
    print(
        f"Бот запущен: @{me['result'].get('username', '?')}. "
        f"Режим ChatGPT: {gpt_state}. "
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

        cleanup_pending(time.time())

        for update in response["result"]:
            offset = update["update_id"] + 1

            if "callback_query" in update:
                try:
                    handle_callback(
                        token, deepgram_api_key, openai_api_key,
                        update["callback_query"],
                    )
                except Exception:
                    print("Unhandled callback processing error:", flush=True)
                    traceback.print_exc()
                continue

            message = update.get("message") or update.get("edited_message")
            if message:
                try:
                    handle_message(token, deepgram_api_key, openai_api_key, message)
                except Exception:
                    print("Unhandled message processing error:", flush=True)
                    traceback.print_exc()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОстановлено.")
