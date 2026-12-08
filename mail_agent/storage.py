"""Encrypted state with synchronous, durable checkpoints before any mail send."""
import base64
import gzip
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class SafeError(Exception):
    """An error safe to display without leaking credentials or message contents."""


def http_json(url, payload=None, headers=None, method=None, timeout=40):
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise SafeError("Ответ сервиса слишком большой")
        return json.loads(raw)
    except HTTPError as exc:
        # Never include response body, request URL, bot token or provider exception text.
        raise SafeError(f"Сервис вернул HTTP {exc.code}") from None


def fresh_state():
    return {"version": 1, "offset": 0, "messages": {}, "drafts": {}, "last_scan": 0, "accounts": {}}


class Cipher:
    def __init__(self, key):
        try:
            key = base64.b64decode(key, validate=True)
        except Exception:
            raise SafeError("MAIL_STATE_KEY должен быть base64-ключом из 32 случайных байт") from None
        if len(key) != 32:
            raise SafeError("MAIL_STATE_KEY должен содержать 32 случайных байта")
        self.aes = AESGCM(key)

    def encode(self, state):
        raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()
        nonce = os.urandom(12)
        return b"MA1" + nonce + self.aes.encrypt(nonce, gzip.compress(raw), b"mail-agent/v1")

    def decode(self, raw):
        try:
            if raw[:3] != b"MA1":
                raise ValueError()
            data = gzip.decompress(self.aes.decrypt(raw[3:15], raw[15:], b"mail-agent/v1"))
            state = json.loads(data)
            if state.get("version") != 1 or not all(k in state for k in fresh_state()):
                raise ValueError()
            return state
        except Exception:
            raise SafeError("Не удалось расшифровать базу. Автоматический сброс запрещён") from None


class LocalStore:
    def __init__(self, path, key):
        self.path, self.cipher = Path(path), Cipher(key)

    def load(self, initialize=False):
        if self.path.exists():
            if initialize:
                raise SafeError("База уже существует; инициализация не перезаписывает её")
            return self.cipher.decode(self.path.read_bytes())
        if not initialize:
            raise SafeError("База отсутствует. Для первого запуска нужен --initialize")
        state = fresh_state()
        self.save(state)
        return state

    def save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".state-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(self.cipher.encode(state))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            if os.name == "posix":
                directory = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)


class GitHubStore:
    """Only ciphertext is committed, to a dedicated branch; every write uses a SHA lease."""
    branch = "mail-state"
    filename = "mail-state.enc"

    def __init__(self, repo, token, key):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise SafeError("Некорректный GITHUB_REPOSITORY")
        self.base = f"https://api.github.com/repos/{repo}"
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "mail-agent"}
        self.cipher, self.sha = Cipher(key), None

    def call(self, path, payload=None, method=None):
        return http_json(self.base + path, payload, self.headers, method)

    def load(self, initialize=False):
        if initialize:
            try:
                self.call("/git/ref/heads/" + self.branch)
            except SafeError as exc:
                if str(exc) != "Сервис вернул HTTP 404":
                    raise
                repo = self.call("")
                ref = self.call("/git/ref/heads/" + quote(repo["default_branch"], safe=""))
                self.call("/git/refs", {"ref": "refs/heads/" + self.branch, "sha": ref["object"]["sha"]})
        try:
            result = self.call(f"/contents/{self.filename}?ref={self.branch}")
        except SafeError as exc:
            if not initialize or str(exc) != "Сервис вернул HTTP 404":
                raise SafeError("База GitHub недоступна; работа остановлена без сброса состояния") from None
            state = fresh_state()
            self.save(state)
            return state
        if initialize:
            raise SafeError("База уже существует; повторная инициализация запрещена")
        self.sha = result["sha"]
        return self.cipher.decode(base64.b64decode(result["content"]))

    def save(self, state):
        ciphertext = self.cipher.encode(state)
        if len(ciphertext) > 850_000:
            raise SafeError("База превысила лимит; отправка остановлена до обслуживания")
        payload = {"message": "Update encrypted mail-agent state", "branch": self.branch,
                   "content": base64.b64encode(ciphertext).decode()}
        if self.sha:
            payload["sha"] = self.sha
        result = self.call("/contents/" + self.filename, payload, "PUT")
        self.sha = result["content"]["sha"]
