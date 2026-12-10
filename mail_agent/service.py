"""Owner-only Telegram interface; two distinct, expiring confirmations per exact draft."""
import hashlib
import json
import re
import secrets
import time
from email.utils import make_msgid

from .providers import address, line
from .storage import SafeError, http_json
from . import presentation as view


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

    def send_html(self, text, silent=False):
        # Only presentation.native_messages generates this HTML. All mail/model data is escaped there.
        return self.call('sendMessage', {'chat_id': self.chat_id, 'text': visible(text),
            'parse_mode': 'HTML', 'protect_content': True, 'disable_notification': silent,
            'link_preview_options': {'is_disabled': True}})['message_id']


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
            self.tg.send("📬 Почтовый помощник\n\nТекст письма находится внутри сворачиваемой цитаты. Нажми стрелку в цитате — она раскроется сразу, без ожидания бота.\n\n/inbox — последние 5 писем\n/inbox 2 — следующая страница\n/status — состояние подключения\n\nНовые письма и команды обрабатываются при очередном запуске GitHub. Старые кнопки «Открыть» относятся к прежнему формату.\n\n" + ("Отправка включена: для каждого письма нужны два отдельных подтверждения." if self.allow_send else "Отправка писем выключена."))
        elif command == "/status":
            uncertain = sum(d["status"] in ("sending", "unknown") for d in self.state["drafts"].values())
            ai = "подключён" if self.analyzer.key else "не подключён — доступны темы и исходный текст"
            text = ("ℹ️ Состояние помощника\n\nЯщики: " + ", ".join(view.ACCOUNT_NAMES.get(key, key) for key in self.adapters)
                    + f"\nИИ-анализ: {ai}\nОтправка: {'два подтверждения для каждого письма' if self.allow_send else 'выключена'}"
                    + f"\nПисем в списке: {len(self.state['messages'])}\n\nПроверка почты и обработка кнопок — примерно раз в 15 минут, возможны задержки GitHub.")
            if uncertain:
                text += f"\nОтправок с непроверенным результатом: {uncertain}"
            self.tg.send(text)
        elif command == "/inbox":
            if rest and not re.fullmatch(r'[1-9]\d{0,3}', rest):
                raise SafeError('Напиши /inbox или /inbox 2 для следующей страницы')
            self.show_cards(page=int(rest) - 1 if rest else 0)
        elif command == "/read":
            message = self.get_message(rest)
            self.tg.send(*view.detail(rest, message, ai_enabled=bool(self.analyzer.key)))
        elif command == "/draft":
            message = self.get_message(rest)
            body = message["analysis"].get("reply", "")
            if not body or not view.analyzed(message):
                self.tg.send("Для этого письма пока нет черновика ИИ.", view.menu())
            else:
                self.create_draft(rest, body)
        elif command == "/reply":
            key, _, body = rest.partition(" ")
            self.create_draft(key, body)
        else:
            self.tg.send("Открой список кнопкой «Все письма» или напиши /help.", view.menu())

    def show_inbox(self, page=0, keys=None, headline="📬 Письма"):
        items = list(self.state["messages"].items())
        if keys is not None:
            items = [(key, message) for key, message in items if key in keys]
        self.tg.send(*view.inbox(items, page, headline, digest=keys is not None))

    def show_cards(self, keys=None, headline='📬 Письма', page=0):
        items = sorted(self.state['messages'].items(), key=lambda item: view.timestamp(item[1]), reverse=True)
        introduction = headline + '\nТекст раскрывается стрелкой в цитате — сразу, без ожидания бота.'
        if keys is not None:
            items = [(key, message) for key, message in items if key in keys]
        else:
            pages = max(1, (len(items) + view.PAGE_SIZE - 1) // view.PAGE_SIZE)
            page = min(max(0, page), pages - 1)
            items = items[page * view.PAGE_SIZE:(page + 1) * view.PAGE_SIZE]
            introduction += f'\nСтраница {page + 1} из {pages}.'
            if page + 1 < pages:
                introduction += f' Следующая: /inbox {page + 2}'
        if not self.analyzer.key:
            introduction += '\nИИ-анализ пока не подключён — показан исходный текст.'
        if not items:
            self.tg.send('Пока нет писем. Они появятся после проверки почты.')
            return
        for number, payload in enumerate(view.native_messages(items, introduction)):
            if number:
                time.sleep(1.05)
            self.tg.send_html(payload, silent=number > 0)

    def navigate(self, data):
        pieces = data.split(":")
        if len(pieces) != 3:
            raise SafeError("Не удалось открыть кнопку. Нажми «Все письма» заново")
        _, action, value = pieces
        if action == "inbox" and value.isdigit() and len(value) <= 6:
            self.show_inbox(page=int(value))
        elif action == "status":
            self.command("/status")
        elif action in ("read", "draft"):
            self.command(("/read " if action == "read" else "/draft ") + value)
        elif action == "text":
            message = self.get_message(value)
            body = visible(view.mail_text(message.get("body")) or "Текст отсутствует.")
            for start in range(0, len(body), 1600):
                self.tg.send("📄 Исходный текст письма\n\n" + body[start:start + 1600], view.menu())
        else:
            raise SafeError("Кнопка устарела. Нажми «Все письма» заново")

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
        if data.startswith("ui:"):
            self.navigate(data)
            return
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
        added, updated = [], []
        analysis_failed = False
        analysis_budget = 10
        for account, adapter in self.adapters.items():
            known = {m["remote_id"] for m in self.state["messages"].values() if m["account"] == account}
            try:
                messages = adapter.collect(known, limit=10)
            except Exception:
                self.tg.send(f"Не удалось проверить {view.ACCOUNT_NAMES.get(account, account)}. Проверь доступ к ящику.", view.menu())
                continue
            for message in messages:
                message["analysis"] = {"source": "pending"}
                key = secrets.token_hex(4)
                self.state["messages"][key] = message
                self.save()
                added.append(key)
        # A newly connected AI also processes the already imported demo records, newest first.
        pending = sorted(self.state["messages"].items(), key=lambda item: view.timestamp(item[1]), reverse=True)
        for key, message in pending:
            if view.analyzed(message):
                continue
            if not self.analyzer.key and message.get("analysis", {}).get("source") == "none":
                continue
            if self.analyzer.key and (analysis_failed or analysis_budget <= 0):
                break
            try:
                message["analysis"] = self.analyzer.analyze(message)
            except Exception:
                analysis_failed = True
                break
            if self.analyzer.key:
                analysis_budget -= 1
                updated.append(key)
                self.save()
        # The mailbox stays unchanged. State retention doesn't reset the Telegram offset.
        cutoff = self.now() - 30 * 86400
        self.state["messages"] = {k: m for k, m in self.state["messages"].items() if m["received"] >= cutoff}
        self.state["drafts"] = {k: d for k, d in self.state["drafts"].items() if d["created"] >= cutoff}
        self.state["last_scan"] = self.now()
        self.save()
        if analysis_failed:
            self.tg.send("ИИ не смог завершить разбор. Письма сохранены: темы и исходный текст доступны. Разбор повторится при следующей проверке.", view.menu())
        if added or updated:
            headline = f"📬 Добавлено в список: {len(added)}" if added else f"✨ Разобрано ИИ: {len(updated)}"
            self.show_cards(keys=set(added + updated), headline=headline)
        elif self.state.get("interface_version") != 4:
            self.show_cards(headline="📬 Новый формат: сворачиваемые письма")
        self.state["interface_version"] = 4
        self.save()
