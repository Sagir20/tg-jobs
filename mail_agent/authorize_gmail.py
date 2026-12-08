"""Run locally: use Google's OAuth library; never print credentials or commit them."""
import argparse
import json
import os
import sys
from pathlib import Path

from .storage import SafeError


def authorize(factory, client_file, purpose, output):
    scope = "https://www.googleapis.com/auth/gmail." + ("readonly" if purpose == "read" else "send")
    flow = factory.from_client_secrets_file(client_file, [scope])
    credentials = flow.run_local_server(host="localhost", port=0, access_type="offline", prompt="consent",
                                        include_granted_scopes="false", authorization_prompt_message="",
                                        success_message="Доступ получен. Закрой эту вкладку и вернись в терминал.")
    if not credentials.refresh_token:
        raise SafeError("Google не выдал refresh token; новый доступ не сохранён")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    data = {"client_id": credentials.client_id, "client_secret": credentials.client_secret,
            "refresh_token": credentials.refresh_token}
    # Refuse to overwrite an existing credential file. Restrictive permissions from creation.
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-file", required=True, help="Downloaded Desktop OAuth client JSON, outside git")
    parser.add_argument("--purpose", choices=("read", "send"), default="read")
    args = parser.parse_args()
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
        output = authorize(InstalledAppFlow, args.client_file, args.purpose,
                           f".mail-agent/gmail-{args.purpose}.oauth.json")
        print(f"Доступ сохранён локально: {output}. Перенеси поля в GitHub Secret MAIL_ACCOUNTS_JSON. Не отправляй файл в чат или git.")
    except ImportError:
        print("Сначала установи зависимости: python -m pip install -r mail_agent/oauth-requirements.txt", file=sys.stderr)
        return 1
    except Exception:
        print("Не удалось получить или сохранить доступ. Проверь client JSON и Google OAuth; секретные детали скрыты", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
