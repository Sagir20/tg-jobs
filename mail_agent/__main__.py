import argparse
import contextlib
import json
import os
import sys
import time
from pathlib import Path

from .analysis import Analyzer
from .providers import providers
from .service import Agent, Telegram
from .storage import GitHubStore, LocalStore, SafeError


@contextlib.contextmanager
def lock(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    stream = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            stream.write(b"0")
            stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        stream.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="One GitHub Actions cycle")
    parser.add_argument("--initialize", action="store_true", help="Create state once; never overwrite existing state")
    args = parser.parse_args()
    try:
        owner, chat = int(os.environ["MAIL_TG_USER_ID"]), int(os.environ["MAIL_TG_CHAT_ID"])
        if owner <= 0 or chat != owner:
            raise SafeError("Разрешён только личный Telegram-чат владельца; user_id и chat_id должны совпадать")
        token, key = os.environ["MAIL_TG_TOKEN"], os.environ["MAIL_STATE_KEY"]
        adapters = providers(json.loads(os.environ["MAIL_ACCOUNTS_JSON"]))
        analyzer = Analyzer(os.environ.get("MAIL_OPENAI_API_KEY", ""), os.environ.get("MAIL_MODEL", ""))
        if os.environ.get("MAIL_STORAGE", "local") == "github":
            store = GitHubStore(os.environ["GITHUB_REPOSITORY"], os.environ["MAIL_GITHUB_TOKEN"], key)
        else:
            store = LocalStore(os.environ.get("MAIL_STATE_PATH", ".mail-agent/state.enc"), key)
        tg = Telegram(token, chat)
        tg.check()
        with lock(os.environ.get("MAIL_LOCK_PATH", ".mail-agent/process.lock")):
            state = store.load(initialize=args.initialize)
            agent = Agent(store, state, tg, owner, chat, adapters, analyzer,
                          allow_send=os.environ.get("MAIL_ALLOW_SEND", "false").lower() == "true")
            while True:
                # Poll even when the previous scan failed; outgoing mail still needs owner callbacks.
                for update in tg.updates(state["offset"], timeout=0 if args.once else 20):
                    agent.handle(update)
                if agent.now() - state["last_scan"] >= 600:
                    agent.scan()
                if args.once:
                    break
    except SafeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        # Provider exception text can contain bot URLs, passwords or full mail bodies.
        print("Работа остановлена. Проверь конфигурацию, сеть и хранилище; секретные детали скрыты", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
