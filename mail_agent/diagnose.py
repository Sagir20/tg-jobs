"""Read-only queue/state diagnostics, encrypted to the private setup session."""
import base64
import json
import os
import sys
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from .service import Telegram
from .storage import GitHubStore, SafeError


def inspect_queue(tg, state, owner, chat):
    updates = tg.updates(state['offset'])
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
        state = GitHubStore(os.environ['GITHUB_REPOSITORY'], os.environ['MAIL_GITHUB_TOKEN'], os.environ['MAIL_STATE_KEY']).load()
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
