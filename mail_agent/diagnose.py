"""Read-only queue/state diagnostics, encrypted to the private setup session."""
import base64
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from .service import Agent, Telegram
from .analysis import Analyzer
from . import presentation as view
from .storage import GitHubStore, SafeError


def inspect_queue(tg, state, owner, chat, updates=None):
    updates = tg.updates(state['offset']) if updates is None else updates
    result = {'offset': state['offset'], 'mail_count': len(state['messages']),
              'last_scan': int(state['last_scan']), 'ui': state.get('interface_version'),
              'updates': len(updates), 'callbacks': 0, 'owner': 0, 'chat': 0,
              'private': 0, 'read_known': 0, 'messages': 0}
    for update in updates:
        if 'message' in update:
            result['messages'] += 1
        cb = update.get('callback_query')
        if not cb:
            continue
        result['callbacks'] += 1
        message = cb.get('message', {})
        result['owner'] += cb.get('from', {}).get('id') == owner
        result['chat'] += message.get('chat', {}).get('id') == chat
        result['private'] += message.get('chat', {}).get('type') == 'private'
        pieces = cb.get('data', '').split(':')
        result['read_known'] += len(pieces) == 3 and pieces[:2] == ['ui', 'read'] and pieces[2] in state['messages']
    return result


def watch_buttons(tg, store, state, owner, chat, seconds):
    if not 1 <= seconds <= 300 or owner <= 0 or owner != chat:
        raise SafeError('Invalid button watch settings')
    adapters = {key: SimpleNamespace(config={'address': identity}) for key, identity in state['accounts'].items()}
    agent = Agent(store, state, tg, owner, chat, adapters, Analyzer(), allow_send=False)
    result = {'phase': 'watch', 'callbacks': 0, 'owner': 0, 'chat': 0, 'private': 0,
              'read_known': 0, 'handled': 0, 'offset_before': state['offset']}
    tg.send('Проверка кнопок включена на 5 минут. Нажми сейчас «Открыть · VISA» в существующем списке. Во время этой проверки ответ должен прийти сразу. Отправка писем выключена.')
    print('MAIL_BUTTON_LISTENER_READY', flush=True)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        updates = tg.updates(state['offset'], timeout=20)
        counts = inspect_queue(tg, state, owner, chat, updates=updates)
        for key in ('callbacks', 'owner', 'chat', 'private', 'read_known'):
            result[key] += counts[key]
        for update in updates:
            cb = update.get('callback_query', {})
            action = cb.get('data', '').split(':')
            is_read = len(action) == 3 and action[:2] == ['ui', 'read'] and action[2] in state['messages']
            authorized = agent.authorized(cb.get('from', {}), cb.get('message', {}))
            agent.handle(update)
            if is_read and authorized:
                result['handled'] += 1
        if result['handled']:
            break
    result['offset_after'] = state['offset']
    return result


def main():
    try:
        request = json.loads(Path('mail_agent/diagnostic-request.json').read_text())
        if not request['created_at'] <= time.time() <= request['expires_at']:
            raise SafeError('Diagnostic request expired')
        public = serialization.load_der_public_key(base64.b64decode(request['public_key'], validate=True))
        if not isinstance(public, rsa.RSAPublicKey) or public.key_size < 3072:
            raise SafeError('Invalid diagnostic public key')
        owner, chat = int(os.environ['MAIL_TG_USER_ID']), int(os.environ['MAIL_TG_CHAT_ID'])
        tg = Telegram(os.environ['MAIL_TG_TOKEN'], chat)
        me = tg.call('getMe', {})
        if me.get('username', '').lower() != request['bot_username'].lower():
            raise SafeError('Unexpected bot')
        tg.check()
        store = GitHubStore(os.environ['GITHUB_REPOSITORY'], os.environ['MAIL_GITHUB_TOKEN'], os.environ['MAIL_STATE_KEY'])
        state = store.load()
        if request.get('preview_sender'):
            if owner <= 0 or owner != chat:
                raise SafeError('Invalid owner configuration')
            selected = sorted(((key, message) for key, message in state['messages'].items()
                               if view.sender(message).casefold() == request['preview_sender'].casefold()),
                              key=lambda item: view.timestamp(item[1]), reverse=True)
            if not selected:
                raise SafeError('No matching message for preview')
            adapters = {key: SimpleNamespace(config={'address': identity}) for key, identity in state['accounts'].items()}
            agent = Agent(store, state, tg, owner, chat, adapters, Analyzer(), allow_send=False)
            agent.show_cards(keys={selected[0][0]}, headline='📬 Проверка нового формата: текст раскрывается в цитате')
            result = {'phase': 'native_preview', 'delivered': 1}
        elif request.get('watch_seconds'):
            result = watch_buttons(tg, store, state, owner, chat, request['watch_seconds'])
        else:
            result = inspect_queue(tg, state, owner, chat)
        result['configured_ids'] = [owner, chat]
        encrypted = public.encrypt(json.dumps(result, separators=(',', ':')).encode(),
            padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=b'mail-agent-enrollment/v1'))
        print('MAIL_QUEUE_DIAGNOSTIC=' + base64.b64encode(encrypted).decode())
        return 0
    except Exception:
        print('Diagnostics failed. Credential and mailbox details hidden.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
