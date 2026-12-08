"""One-off token check and owner proof; never logs tokens, Telegram IDs or updates."""
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .service import Telegram
from .providers import Gmail, Imap, providers
from .storage import Cipher, SafeError, http_json


def verify_accounts(accounts_json):
    """Check read access without fetching messages or returning secrets."""
    try:
        configs = json.loads(accounts_json)
    except (ValueError, TypeError):
        raise SafeError("Не заполнен корректный MAIL_ACCOUNTS_JSON") from None
    adapters = providers(configs)
    for adapter in adapters.values():
        if any(value for key, value in adapter.config.items() if key.startswith("send_")):
            raise SafeError("Для пробного запуска нужны только данные чтения")
        if isinstance(adapter, Gmail):
            token = adapter.token()
            profile = http_json("https://gmail.googleapis.com/gmail/v1/users/me/profile",
                                headers={"Authorization": "Bearer " + token})
            if profile.get("emailAddress", "").lower() != adapter.config["address"].lower():
                raise SafeError("Адрес Gmail не совпадает с подключённым аккаунтом")
        elif isinstance(adapter, Imap):
            import imaplib
            import ssl
            with imaplib.IMAP4_SSL(adapter.hosts[0], 993, ssl_context=ssl.create_default_context(), timeout=30) as client:
                client.login(adapter.config["address"], adapter.config["password"])
                status, _ = client.select("INBOX", readonly=True)
                if status != "OK":
                    raise SafeError("Не удалось открыть входящие только для чтения")
    canonical = json.dumps(configs, sort_keys=True, separators=(",", ":")).encode()
    return {"accounts_ready": sorted(adapters), "accounts_digest": hashlib.sha256(canonical).hexdigest()}


def probe(tg, request, now=None):
    now = time.time() if now is None else now
    if not request["created_at"] <= now <= request["expires_at"]:
        raise SafeError("Запрос привязки просрочен; нужен новый одноразовый код")
    if not re.fullmatch(r"[a-f0-9]{64}", request["code_sha256"]):
        raise SafeError("Некорректный запрос привязки")
    public_key = serialization.load_der_public_key(base64.b64decode(request["public_key"], validate=True))
    if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size < 3072:
        raise SafeError("Некорректный ключ защиты результата")
    me = tg.call("getMe", {})
    if not me.get("is_bot") or me.get("username", "").lower() != request["bot_username"].lower():
        raise SafeError("Токен принадлежит другому боту. Проверь MAIL_TG_TOKEN")
    tg.check()
    matches = set()
    updates = tg.updates(0)
    counts = {"updates": len(updates), "private": 0, "fresh": 0, "start": 0, "code_matches": 0, "latest_date": 0}
    for update in updates:
        message = update.get("message", {})
        actor, chat = message.get("from", {}), message.get("chat", {})
        parts = message.get("text", "").split()
        counts["private"] += chat.get("type") == "private"
        counts["fresh"] += message.get("date", 0) >= request["created_at"] - 300
        counts["start"] += len(parts) == 2 and parts[0] == "/start"
        counts["code_matches"] += len(parts) == 2 and hmac.compare_digest(hashlib.sha256(parts[1].encode()).hexdigest(), request["code_sha256"])
        counts["latest_date"] = max(counts["latest_date"], message.get("date", 0))
        if (chat.get("type") != "private" or actor.get("is_bot") or not isinstance(actor.get("id"), int)
                or actor["id"] <= 0 or actor["id"] != chat.get("id")
                or message.get("date", 0) < request["created_at"] - 300
                or any(k in message for k in ("forward_origin", "forward_from", "forward_from_chat", "via_bot"))):
            continue
        if len(parts) != 2 or parts[0] != "/start":
            continue
        code_hash = hashlib.sha256(parts[1].encode()).hexdigest()
        if hmac.compare_digest(code_hash, request["code_sha256"]):
            matches.add(actor["id"])
    if not matches:
        encrypted = public_key.encrypt(json.dumps(counts).encode(), padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=b"mail-agent-enrollment/v1"))
        return {"bot_username": me["username"], "waiting": True, "encrypted_diagnostic": base64.b64encode(encrypted).decode()}
    if len(matches) != 1:
        raise SafeError("Код использован разными аккаунтами. Нужен новый код")
    owner = matches.pop()
    payload = json.dumps({"bot_username": me["username"], "user_id": owner, "chat_id": owner}).encode()
    encrypted = public_key.encrypt(payload, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=b"mail-agent-enrollment/v1"))
    tg.chat_id = owner
    tg.send("Проверка подключения прошла. Одноразовый код подтверждён для твоего личного чата.\n\nТвой Telegram ID: " + str(owner) + "\n\nПочтовые ящики пока не подключены. Отправка писем выключена.")
    return {"bot_username": me["username"], "waiting": False, "encrypted_result": base64.b64encode(encrypted).decode()}


def check_configuration(tg, request, user_id, chat_id, state_key="", now=None, accounts_json=""):
    """Return configured IDs encrypted to the private setup session; never send to an unverified ID."""
    now = time.time() if now is None else now
    if not request["created_at"] <= now <= request["expires_at"]:
        raise SafeError("Запрос проверки просрочен")
    public_key = serialization.load_der_public_key(base64.b64decode(request["public_key"], validate=True))
    if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size < 3072:
        raise SafeError("Некорректный ключ защиты результата")
    me = tg.call("getMe", {})
    if not me.get("is_bot") or me.get("username", "").lower() != request["bot_username"].lower():
        raise SafeError("Токен принадлежит другому боту")
    tg.check()
    try:
        user, chat = int(user_id), int(chat_id)
    except (ValueError, TypeError):
        raise SafeError("Не заполнены MAIL_TG_USER_ID и MAIL_TG_CHAT_ID") from None
    if user <= 0 or user != chat:
        raise SafeError("Telegram ID должны быть положительными и совпадать для личного чата")
    if state_key:
        Cipher(state_key)
    result = {"bot_username": me["username"], "user_id": user, "chat_id": chat,
              "state_key_ready": bool(state_key)}
    if request.get("check_mail"):
        result.update(verify_accounts(accounts_json))
    payload = json.dumps(result).encode()
    encrypted = public_key.encrypt(payload, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=b"mail-agent-enrollment/v1"))
    return base64.b64encode(encrypted).decode()


def main():
    try:
        request = json.loads(Path("mail_agent/enrollment-request.json").read_text(encoding="utf-8"))
        if request.get("check_configuration"):
            encrypted = check_configuration(Telegram(os.environ["MAIL_TG_TOKEN"], 0), request,
                os.environ.get("MAIL_TG_USER_ID"), os.environ.get("MAIL_TG_CHAT_ID"), os.environ.get("MAIL_STATE_KEY", ""),
                accounts_json=os.environ.get("MAIL_ACCOUNTS_JSON", ""))
            print("OWNER_CONFIG_RESULT=" + encrypted)
            return 0
        result = probe(Telegram(os.environ["MAIL_TG_TOKEN"], 0), request)
        print("BOT_VERIFIED @" + result["bot_username"])
        if result["waiting"]:
            print("ENROLLMENT_WAITING")
            print("ENROLLMENT_DIAGNOSTIC=" + result["encrypted_diagnostic"])
        else:
            print("ENROLLMENT_RESULT=" + result["encrypted_result"])
        return 0
    except SafeError as exc:
        print(str(exc), file=sys.stderr)
    except Exception:
        print("Проверка не завершена. Проверь Secret и сеть; секретные детали скрыты", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
