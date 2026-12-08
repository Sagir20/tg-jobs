"""Owner-only Telegram interface; two distinct, expiring confirmations per exact draft."""
import hashlib
import json
import re
import secrets
import time
from email.utils import make_msgid

from .providers import address, line
from .storage import SafeError, http_json


def visible(text):
    # Render plaintext, disable previews, remove control/bidi chars that can disguise recipients.
    return "".join(c for c in str(text) if c in "\n\t" or (ord(c) >= 32 and c not in "\u007f\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"))


class Telegram:
    def __init__(self, token, chat_id):
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise SafeError("Некорректный MAIL_TG_TOKEN")
        self.base, self.chat_id = "https://api.telegram.org/bot" + token + "/", chat_id

    def call(self, method, data):
        result = http_json(self.base + method, data)
        if not result.get("ok"):
            raise SafeError("Telegram не выполнил запрос")
        return result["result"]

    def check(self):
        if self.call("getWebhookInfo", {}).get("url"):
            raise SafeError("У бота уже настроен webhook. Нужен отдельный почтовый бот")

    def updates(self, offset, timeout=0):
        return self.call("getUpdates", {"offset": offset, "timeout": timeout,
                        "limit": 100, "allowed_updates": ["message", "callback_query"]})

    def send(self, text, buttons=None):
        data = {"chat_id": self.chat_id, "text": visible(text), "protect_content": True,
                "link_preview_options": {"is_disabled": True}}
        if buttons:
            data["reply_markup"] = {"inline_keyboard": buttons}
        return self.call("sendMessage", data)["message_id"]

    def answer(self, callback_id):
        # Callback queries may expire while GitHub sleeps. Acknowledgement isn't authorization.
        try:
            self.call("answerCallbackQuery", {"callback_query_id": callback_id})
        except SafeError:
            pass


def digest(draft):
    keys = ("account", "sender", "source", "to", "subject", "body", "message_id", "thread_id", "outgoing_id")
    return hashlib.sha256(json.dumps({k: draft[k] for k in keys}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Agent:
    def __init__(self, store, state, telegram, owner, chat, adapters, analyzer, allow_send=False, now=time.time):
        self.store, self.state, self.tg = store, state, telegram
        self.owner, self.chat, self.adapters, self.analyzer = owner, chat, adapters, analyzer
        self.allow_send, self.now = allow_send, now
        for key, adapter in adapters.items():
            identity = adapter.config["address"].lower()
            old_identity = self.state["accounts"].get(key)
            if old_identity and old_identity != identity:
                raise SafeError("Адрес существующего ящика изменился; сначала нужна явная миграция базы")
            self.state["accounts"][key] = identity
        self.save()

    def save(self):
        self.store.save(self.state)

    def authorized(self, actor, message):
        return (actor.get("id") == self.owner and not actor.get("is_bot", False)
                and message.get("chat", {}).get("id") == self.chat
                and message.get("chat", {}).get("type") == "private")

    def handle(self, update):
        # Persist an update as consumed BEFORE effects. On crashes, never replay a send command.
        if not isinstance(update.get("update_id"), int) or update["update_id"] < self.state["offset"]:
            return
        self.state["offset"] = update["update_id"] + 1
        self.save()
        if "callback_query" in update:
            cb = update["callback_query"]
            message = cb.get("message", {})
            if self.authorized(cb.get("from", {}), message):
                self.tg.answer(cb["id"])
                try:
                    self.callback(cb.get("data", ""), message.get("message_id"))
                except SafeError as exc:
                    self.tg.send(str(exc))
            return
        message = update.get("message", {})
        if not self.authorized(message.get("from", {}), message):
            return
        if any(k in message for k in ("forward_origin", "forward_from", "forward_from_chat", "via_bot")):
            self.tg.send("Команды принимаются только напрямую от тебя, без пересылки")
            return
        try:
            self.command(message.get("text", ""))
        except SafeError as exc:
            self.tg.send(str(exc))

    def command(self, text):
        command, _, rest = text.strip().partition(" ")
        if command in ("/start", "/help"):
            self.tg.send("Почтовый помощник\n/inbox — последние письма\n/read ID — сводка\n/draft ID — предложить ответ\n/reply ID ТЕКСТ — твой ответ\n/status — состояние\n\nНа GitHub команды обрабатываются при очередном запуске (обычно раз в 15 минут; возможны задержки). Для отправки нужны два отдельных нажатия. Вложения не отправляются.")
        elif command == "/status":
            uncertain = sum(d["status"] in ("sending", "unknown") for d in self.state["drafts"].values())
            self.tg.send(f"Ящики: {', '.join(self.adapters)}\nРежим: {self.analyzer.mode}\nОтправка: {'включена с двойным подтверждением' if self.allow_send else 'выключена'}\nПисем в базе: {len(self.state['messages'])}\nОтправок с непроверенным результатом: {uncertain}")
        elif command == "/inbox":
            messages = list(self.state["messages"].items())[-10:]
            self.tg.send("\n\n".join(f"{key} · {m['account']} · {m['analysis']['category']}\n{m['subject']}" for key, m in reversed(messages)) or "В базе пока нет писем")
        elif command == "/read":
            message = self.get_message(rest)
            a = message["analysis"]
            self.tg.send(f"{rest} · {message['account']}\nОт: {message['from']}\nТема: {message['subject']}\nКатегория: {a['category']}\nСрок: {a['deadline'] or 'не указан'}\n\nСводка ИИ (может ошибаться):\n{a['summary']}\n\nПредпросмотр исходного письма (чужой текст):\n{message['body'][:1300]}")
        elif command == "/draft":
            message = self.get_message(rest)
            body = message["analysis"].get("reply", "")
            if not body:
                self.tg.send(f"Нет предложения ответа. Напиши /reply {rest} ТЕКСТ_ОТВЕТА")
            else:
                self.create_draft(rest, body)
        elif command == "/reply":
            key, _, body = rest.partition(" ")
            self.create_draft(key, body)
        else:
            self.tg.send("Используй /help. Свободный текст не исполняется как команда")

    def get_message(self, key):
        if key not in self.state["messages"]:
            raise SafeError("Письмо не найдено. Открой /inbox")
        return self.state["messages"][key]

    def create_draft(self, key, body):
        message = self.get_message(key)
        body = visible(body).strip()
        if not body or len(body) > 1000:
            raise SafeError("Текст ответа должен содержать от 1 до 1000 символов")
        to = address(message["recipient"])
        subject = line("Re: " + message["subject"][:230])
        draft = {"account": message["account"], "sender": self.adapters[message["account"]].config["address"],
                 "source": key, "to": to, "subject": subject, "body": body,
                 "message_id": message["message_id"], "thread_id": message["thread_id"],
                 "outgoing_id": make_msgid(), "status": "preview", "created": self.now(),
                 "expires": self.now() + 86400, "nonce": secrets.token_hex(12), "preview_id": None,
                 "confirm_nonce": "", "confirm_id": None, "confirm_expires": 0}
        draft["digest"] = digest(draft)
        key = secrets.token_hex(6)
        self.state["drafts"][key] = draft
        self.save()
        preview = self.preview(draft)
        if self.allow_send:
            buttons = [[{"text": "1/2 Проверить отправку", "callback_data": "review:" + key + ":" + draft["nonce"]}],
                       [{"text": "Отменить", "callback_data": "cancel:" + key + ":" + draft["nonce"]}]]
        else:
            preview += "\n\nОтправка отключена. Это только предложение ответа"
            buttons = None
        draft["preview_id"] = self.tg.send(preview, buttons)
        self.save()

    def preview(self, draft):
        return (f"ПРОВЕРЬ ПЕРЕД ОТПРАВКОЙ\nЯщик: {draft['account']}\nОт: {draft['sender']}\nКому: {draft['to']}\n"
                f"Тема: {draft['subject']}\nВложения: нет\n\n{draft['body']}")

    def callback(self, data, message_id):
        if not isinstance(message_id, int):
            raise SafeError("У подтверждения нет исходного сообщения Telegram")
        pieces = data.split(":")
        if len(pieces) != 3:
            raise SafeError("Некорректная кнопка")
        action, key, nonce = pieces
        draft = self.state["drafts"].get(key)
        if not draft or action not in ("review", "send", "cancel"):
            raise SafeError("Подтверждение не найдено")
        if draft["status"] not in ("preview", "confirm"):
            raise SafeError("Это подтверждение уже использовано. Автоматический повтор запрещён")
        if self.now() > draft["expires"] or digest(draft) != draft["digest"]:
            raise SafeError("Ответ изменён или устарел. Создай новый черновик")
        adapter = self.adapters.get(draft["account"])
        if not adapter or adapter.config["address"] != draft["sender"]:
            raise SafeError("Настройки ящика изменились; требуется новый черновик")
        if action in ("review", "cancel"):
            if not secrets.compare_digest(nonce, draft["nonce"]) or message_id != draft["preview_id"]:
                raise SafeError("Кнопка не относится к этому предпросмотру")
            if action == "cancel":
                draft["status"] = "cancelled"
                self.save()
                self.tg.send("Отправка отменена")
                return
            if not self.allow_send:
                raise SafeError("Отправка отключена в настройках")
            if draft["status"] != "preview":
                raise SafeError("Второе подтверждение уже создано")
            draft.update(status="confirm", confirm_nonce=secrets.token_hex(12), confirm_expires=self.now() + 3600)
            self.save()
            draft["confirm_id"] = self.tg.send(self.preview(draft) + "\n\nОтправить именно этот текст этому получателю? Подтверждение действует 1 час.",
                [[{"text": "2/2 Да, отправить это письмо", "callback_data": "send:" + key + ":" + draft["confirm_nonce"]}]])
            self.save()
            return
        if (not self.allow_send or draft["status"] != "confirm" or self.now() > draft["confirm_expires"]
                or not secrets.compare_digest(nonce, draft["confirm_nonce"]) or message_id != draft["confirm_id"]):
            raise SafeError("Второе подтверждение неверно или просрочено")
        # Persist consumed approval REMOTELY before contacting Gmail/SMTP.
        # If SMTP accepts then disconnects, delivery is ambiguous; never retry automatically.
        draft["status"] = "sending"
        self.save()
        try:
            receipt = adapter.send(draft)
        except Exception:
            draft["status"] = "unknown"
            self.save()
            self.tg.send("Результат отправки не подтверждён. Проверь «Отправленные» в почте. Автоматического повтора не будет")
            return
        draft["status"], draft["receipt"] = "sent", receipt
        self.save()
        self.tg.send("Письмо отправлено: " + draft["to"])

    def scan(self):
        for account, adapter in self.adapters.items():
            known = {m["remote_id"] for m in self.state["messages"].values() if m["account"] == account}
            try:
                messages = adapter.collect(known, limit=10)
            except Exception:
                self.tg.send(f"Не удалось проверить {account}. Проверь доступ к ящику; детали и пароли не записываются в журнал")
                continue
            for message in messages:
                try:
                    message["analysis"] = self.analyzer.analyze(message)
                except Exception:
                    self.tg.send(f"Не удалось разобрать письмо из {account}. Оно будет повторно проверено позже")
                    break
                key = secrets.token_hex(4)
                self.state["messages"][key] = message
                self.save()
                a = message["analysis"]
                self.tg.send(f"{key} · {account} · {a['category']}\nОт: {message['from']}\nТема: {message['subject']}\n\nСводка ({self.analyzer.mode}, может ошибаться):\n{a['summary']}\nСрок: {a['deadline'] or 'не указан'}\n\n/read {key}\n/draft {key}")
        # The mailbox stays unchanged. State retention doesn't reset the Telegram offset.
        cutoff = self.now() - 30 * 86400
        self.state["messages"] = {k: m for k, m in self.state["messages"].items() if m["received"] >= cutoff}
        self.state["drafts"] = {k: d for k, d in self.state["drafts"].items() if d["created"] >= cutoff}
        self.state["last_scan"] = self.now()
        self.save()
