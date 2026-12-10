"""Plaintext Telegram views. Mail text is never interpreted as markup or commands."""
from datetime import datetime, timezone, timedelta
from email.utils import parseaddr, parsedate_to_datetime
import unicodedata
import re
from html import escape

ACCOUNT_NAMES = {"gmail": "Gmail", "mail": "Mail.ru", "yandex": "Яндекс"}
MOSCOW = timezone(timedelta(hours=3))
PAGE_SIZE = 5


def clean(value, limit=180):
    text = " ".join(str(value or "").split())
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf"))
    return text if len(text) <= limit else text[:limit - 1] + "…"


def mail_text(value):
    """Normalize layout whitespace without rewriting, translating or removing paragraphs."""
    lines = [re.sub(r'[^\S\r\n]+', ' ', line).strip() for line in str(value or '').splitlines()]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def text_units(text):
    return len(text.encode('utf-16-le')) // 2


def text_chunks(text, limit):
    current, size = [], 0
    for character in text:
        cost = 2 if ord(character) > 0xffff else 1
        if current and size + cost > limit:
            yield ''.join(current)
            current, size = [], 0
        current.append(character)
        size += cost
    if current:
        yield ''.join(current)


def native_messages(items, introduction=''):
    """Expandable quotes are native Telegram controls: no callback/server on expansion."""
    output, grouped, size = [], [], 0
    if introduction:
        grouped.append(escape(introduction))
        size = text_units(introduction)
    for _, message in sorted(items, key=lambda item: timestamp(item[1]), reverse=True):
        metadata = ' · '.join(item for item in (ACCOUNT_NAMES.get(message['account'], message['account']), date_label(message)) if item)
        heading = sender(message) + ' · ' + metadata
        subject = clean(message.get('subject') or 'Без темы', 240)
        analysis_text = ''
        if analyzed(message):
            analysis = message['analysis']
            analysis_text = 'ИИ: ' + clean(analysis.get('category'), 60) + '\n' + mail_text(analysis.get('summary', ''))
            if analysis.get('deadline'):
                analysis_text += '\nСрок из письма: ' + clean(analysis['deadline'], 160)
        header_plain = heading + '\n' + subject + ('\n' + analysis_text if analysis_text else '')
        header_html = '<b>' + escape(heading) + '</b>\n' + escape(subject)
        if analysis_text:
            header_html += '\n' + escape(analysis_text)
        body = mail_text(message.get('body')) or 'Текст отсутствует.'
        # Leave space for metadata, continuation labels and separators; count UTF-16 conservatively.
        budget = min(2800, 3600 - text_units(header_plain) - 70)
        if budget < 1:
            raise ValueError('Mail card header too large')
        chunks = list(text_chunks(body, budget))
        for index, chunk in enumerate(chunks):
            continuation = f'\nПродолжение {index + 1}/{len(chunks)}' if index else ''
            block = header_html + escape(continuation) + '\n<blockquote expandable>' + escape(chunk) + '</blockquote>'
            cost = text_units(header_plain + continuation + '\n' + chunk)
            if grouped and size + cost + 2 > 3800:
                output.append('\n\n'.join(grouped))
                grouped, size = [], 0
            grouped.append(block)
            size += cost + (2 if size else 0)
    if grouped:
        output.append('\n\n'.join(grouped))
    return output


def sender(message):
    name, email = parseaddr(message.get("from", ""))
    return clean(name or email or message.get("from") or "Неизвестный отправитель", 50)


def timestamp(message):
    if isinstance(message.get("sent_at"), (int, float)):
        return message["sent_at"]
    try:
        date = parsedate_to_datetime(message.get("date", ""))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0


def date_label(message, full=False):
    stamp = timestamp(message)
    if not stamp:
        return ""
    try:
        date = datetime.fromtimestamp(stamp, MOSCOW)
        return date.strftime("%d.%m.%Y %H:%M мск" if full else "%d.%m %H:%M")
    except (ValueError, OverflowError, OSError):
        return ""


def analyzed(message):
    # Legacy demo records have a fake category and repeated subject. Never present those as AI work.
    return message.get("analysis", {}).get("source") == "ai"


def menu():
    return [[{"text": "📬 Все письма", "callback_data": "ui:inbox:0"},
             {"text": "ℹ️ Состояние", "callback_data": "ui:status:0"}]]


def inbox(items, page=0, headline="📬 Письма", digest=False):
    items = sorted(items, key=lambda item: timestamp(item[1]), reverse=True)
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    selected = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines = [headline, "Входящие, включая прочитанные."]
    if any(not analyzed(message) for _, message in selected):
        lines.append("Исходные темы писем, без ИИ-разбора.")
    buttons = []
    for number, (key, message) in enumerate(selected, start=page * PAGE_SIZE + 1):
        meta = [ACCOUNT_NAMES.get(message["account"], message["account"]), date_label(message)]
        if message.get("unread") is True:
            meta.append("непрочитано при загрузке")
        lines.extend(["", f"{number}. {sender(message)}", clean(message.get("subject") or "Без темы", 140),
                      " · ".join(value for value in meta if value)])
        if analyzed(message):
            lines.append("ИИ: " + clean(message["analysis"].get("category"), 60))
        buttons.append([{"text": f"{number}. Открыть · {sender(message)}", "callback_data": "ui:read:" + key}])
    if not selected:
        lines.extend(["", "Пока нет писем. Они появятся после проверки Gmail."])
    if digest:
        if len(items) > PAGE_SIZE:
            lines.extend(["", f"Показаны первые {PAGE_SIZE} из {len(items)}. Остальные — в «Все письма»."])
    else:
        lines.extend(["", f"Страница {page + 1} из {pages} · в списке: {len(items)}"])
        navigation = []
        if page:
            navigation.append({"text": "← Назад", "callback_data": f"ui:inbox:{page - 1}"})
        if page + 1 < pages:
            navigation.append({"text": "Дальше →", "callback_data": f"ui:inbox:{page + 1}"})
        if navigation:
            buttons.append(navigation)
    buttons.extend(menu())
    lines.extend(["", "⏳ Кнопки отвечают при следующем запуске бота."])
    return "\n".join(lines), buttons


def detail(key, message, ai_enabled=False):
    metadata = [ACCOUNT_NAMES.get(message["account"], message["account"]), date_label(message, full=True)]
    lines = ["✉️ " + sender(message), ' · '.join(item for item in metadata if item)]
    lines.extend(["От: " + clean(message.get("from"), 320),
                  "Тема: " + clean(message.get("subject") or "Без темы", 240)])
    if message.get("unread") is not None:
        lines.append("При загрузке: " + ("непрочитано" if message["unread"] else "прочитано"))
    if analyzed(message):
        analysis = message["analysis"]
        lines.extend(["", "Кратко — разбор ИИ:", analysis.get("summary", ""),
                      "", "Категория: " + analysis.get("category", "")])
        if analysis.get("deadline"):
            lines.append("Срок из письма: " + analysis["deadline"])
        lines.append("Сводку и сроки стоит сверить с письмом.")
    else:
        lines.extend(["", "ИИ ещё не разобрал это письмо." if ai_enabled else "ИИ-анализ пока не подключён."])
    body = mail_text(message.get('body')) or 'Текст отсутствует.'
    preview = body[:1300].rstrip()
    truncated = len(body) > 1300
    lines.extend(["", "Фрагмент письма:" if truncated else "Текст письма:", preview + ('…' if truncated else '')])
    buttons = [[{"text": "📄 Полный текст", "callback_data": "ui:text:" + key}]] if truncated else []
    if analyzed(message) and message["analysis"].get("reply"):
        buttons.append([{"text": "✍️ Посмотреть черновик ответа", "callback_data": "ui:draft:" + key}])
    buttons.extend(menu())
    return "\n".join(lines), buttons
