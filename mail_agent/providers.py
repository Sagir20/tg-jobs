"""Fixed provider endpoints. The model cannot select destinations or call these adapters."""
import base64
import email.policy
import imaplib
import json
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid
from html.parser import HTMLParser
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen

from .storage import SafeError, http_json

HOSTS = {"mail": ("imap.mail.ru", "smtp.mail.ru"), "yandex": ("imap.yandex.ru", "smtp.yandex.ru")}
SCOPE = "https://www.googleapis.com/auth/gmail."


def line(value, limit=240):
    value = str(value or "")
    if "\r" in value or "\n" in value or any(ord(c) < 32 for c in value):
        raise SafeError("Недопустимый заголовок письма")
    if len(value) > limit:
        raise SafeError("Слишком длинный заголовок письма")
    return value


def address(value):
    value = line(value, 254).strip()
    if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}", value):
        raise SafeError("Нужен один обычный адрес электронной почты")
    return value


def header(value):
    try:
        return str(make_header(decode_header(str(value or "")))).replace("\r", " ").replace("\n", " ")[:240]
    except Exception:
        return "[не удалось прочитать заголовок]"


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if tag in ("p", "br", "div", "li") and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def parse_message(raw, account_id, remote_id):
    msg = message_from_bytes(raw, policy=email.policy.default)
    parts = {"text/plain": [], "text/html": []}
    for part in msg.walk():
        if part.get_content_disposition() == "attachment" or part.is_multipart():
            continue
        kind = part.get_content_type()
        if kind in parts:
            try:
                parts[kind].append(part.get_content()[:16000])
            except Exception:
                pass
    body = "\n".join(parts["text/plain"])
    if not body and parts["text/html"]:
        parser = PlainHTML()
        parser.feed("\n".join(parts["text/html"]))
        body = "".join(parser.parts)
    # Reply-To is untrusted but can be used after the owner reviews it twice.
    recipients = getaddresses(msg.get_all("Reply-To", []) or msg.get_all("From", []))
    recipient = ""
    if len(recipients) == 1:
        try:
            recipient = address(recipients[0][1])
        except SafeError:
            pass
    message_id = str(msg.get("Message-ID", ""))
    if not re.fullmatch(r"<[^<>\s]{1,250}>", message_id):
        message_id = ""
    return {"account": account_id, "remote_id": remote_id, "from": header(msg.get("From")),
            "recipient": recipient, "subject": header(msg.get("Subject")), "body": body[:12000],
            "date": header(msg.get("Date")), "message_id": message_id,
            "thread_id": "", "received": datetime.now(timezone.utc).timestamp()}


class Gmail:
    def __init__(self, config):
        self.config = config

    def token(self, send=False):
        prefix = "send_" if send else ""
        fields = {k: self.config.get(prefix + k, "") for k in ("client_id", "client_secret", "refresh_token")}
        if not all(fields.values()):
            raise SafeError("Не настроен отдельный доступ Gmail для " + ("отправки" if send else "чтения"))
        fields["grant_type"] = "refresh_token"
        try:
            request = Request("https://oauth2.googleapis.com/token", data=urlencode(fields).encode(),
                              headers={"Content-Type": "application/x-www-form-urlencoded"})
            with urlopen(request, timeout=30) as response:
                result = json.load(response)
        except Exception:
            raise SafeError("Не удалось обновить доступ Gmail") from None
        # Fail closed if a broad or unreported scope is returned. Read credentials must not permit send.
        if set(result.get("scope", "").split()) != {SCOPE + ("send" if send else "readonly")}:
            raise SafeError("Gmail выдал неожиданные права; требуется отдельный узкий OAuth-доступ")
        return result["access_token"]

    def collect(self, known, limit=20):
        token = self.token()
        headers = {"Authorization": "Bearer " + token}
        base = "https://gmail.googleapis.com/gmail/v1/users/me"
        profile = http_json(base + "/profile", headers=headers)
        if profile["emailAddress"].lower() != self.config["address"].lower():
            raise SafeError("Адрес Gmail не совпадает с подключённым аккаунтом")
        query = urlencode({"q": "in:inbox newer_than:14d", "maxResults": 100})
        result = http_json(base + "/messages?" + query, headers=headers)
        result_messages = []
        candidates = [m for m in result.get("messages", []) if m["id"] not in known]
        for item in reversed(candidates[:limit]):
            raw = http_json(base + "/messages/" + item["id"] + "?format=raw", headers=headers)
            parsed = parse_message(base64.urlsafe_b64decode(raw["raw"] + "==="), self.config["id"], item["id"])
            parsed["thread_id"] = raw.get("threadId", "")
            parsed["unread"] = "UNREAD" in raw.get("labelIds", [])
            if raw.get("internalDate", "").isdigit():
                parsed["sent_at"] = int(raw["internalDate"]) / 1000
            result_messages.append(parsed)
        return result_messages

    def send(self, draft):
        token = self.token(send=True)
        message = make_reply(draft, self.config["address"])
        # An explicit userId prevents a send token for another Google account being used as 'me'.
        user = quote(self.config["address"], safe="")
        result = http_json(f"https://gmail.googleapis.com/gmail/v1/users/{user}/messages/send",
                           {"raw": base64.urlsafe_b64encode(message.as_bytes()).decode(), "threadId": draft["thread_id"]},
                           {"Authorization": "Bearer " + token})
        return result["id"]


class Imap:
    def __init__(self, config):
        self.config = config
        self.hosts = HOSTS[config["provider"]]

    def collect(self, known, limit=20):
        result_messages = []
        # EXAMINE plus BODY.PEEK: no STORE, deletion, flag or folder mutations.
        with imaplib.IMAP4_SSL(self.hosts[0], 993, ssl_context=ssl.create_default_context(), timeout=30) as client:
            client.login(self.config["address"], self.config["password"])
            status, _ = client.select("INBOX", readonly=True)
            if status != "OK":
                raise SafeError("Не удалось открыть входящие только для чтения")
            validity = client.response("UIDVALIDITY")[1][0].decode()
            since = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%d-%b-%Y")
            status, data = client.uid("search", None, "SINCE", since)
            if status != "OK":
                raise SafeError("Ошибка поиска IMAP")
            uids = [u for u in data[0].split()[-100:] if validity + ":" + u.decode() not in known]
            for uid in uids[:limit]:
                status, meta = client.uid("fetch", uid, "(RFC822.SIZE)")
                if status != "OK":
                    continue
                size = re.search(rb"RFC822.SIZE (\d+)", b" ".join(p for p in meta if isinstance(p, bytes)))
                if not size or int(size[1]) > 1_000_000:
                    continue
                status, data = client.uid("fetch", uid, "(BODY.PEEK[])")
                if status != "OK":
                    continue
                raw = next((p[1] for p in data if isinstance(p, tuple)), None)
                if raw:
                    result_messages.append(parse_message(raw, self.config["id"], validity + ":" + uid.decode()))
        return result_messages

    def send(self, draft):
        password = self.config.get("send_password")
        if not password:
            raise SafeError("Отдельные данные отправки этого ящика не настроены")
        message = make_reply(draft, self.config["address"])
        with smtplib.SMTP_SSL(self.hosts[1], 465, context=ssl.create_default_context(), timeout=30) as smtp:
            smtp.login(self.config["address"], password)
            refused = smtp.send_message(message, from_addr=self.config["address"], to_addrs=[draft["to"]])
            if refused:
                raise SafeError("Сервер отклонил получателя")
        return message["Message-ID"]


def make_reply(draft, sender):
    msg = EmailMessage(policy=email.policy.SMTP)
    msg["From"], msg["To"] = address(sender), address(draft["to"])
    msg["Subject"] = line(draft["subject"])
    msg["Message-ID"] = line(draft["outgoing_id"], 254)
    if draft.get("message_id"):
        msg["In-Reply-To"] = line(draft["message_id"], 254)
        msg["References"] = line(draft["message_id"], 254)
    msg.set_content(draft["body"])
    return msg


def providers(configs):
    result = {}
    if not isinstance(configs, list) or not 1 <= len(configs) <= 3:
        raise SafeError("Нужно настроить от одного до трёх ящиков")
    for config in configs:
        if config.get("id") not in ("gmail", "mail", "yandex") or config["id"] in result:
            raise SafeError("У каждого ящика должен быть уникальный id: gmail, mail или yandex")
        address(config.get("address", ""))
        if config.get("provider") == "gmail":
            result[config["id"]] = Gmail(config)
        elif config.get("provider") in HOSTS and config.get("password"):
            result[config["id"]] = Imap(config)
        else:
            raise SafeError("Неподдерживаемый сервис или отсутствует пароль приложения")
    return result
