import json
import threading
import webbrowser
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

from secretary.storage import database

ROOT = "https://www.googleapis.com/auth/"


class GoogleAuthorizationRequired(RuntimeError):
    pass


def scopes(settings, *, api=None):
    result = []
    if settings.gmail_enabled and api in (None, "gmail"):
        result.append(
            "https://mail.google.com/"
            if settings.allow_permanent_delete
            else ROOT + "gmail.modify"
        )
    if settings.calendar_enabled and api in (None, "calendar"):
        result.extend(
            ROOT + suffix
            for suffix in (
                "calendar.events",
                "calendar.freebusy",
            )
        )
        if api == "calendar" or not settings.calendar_management_enabled:
            result.append(ROOT + "calendar.calendarlist.readonly")
    if (
        settings.calendar_enabled
        and settings.calendar_management_enabled
        and api in (None, "calendar-management")
    ):
        result.extend((ROOT + "calendar.calendarlist", ROOT + "calendar.calendars"))
    if settings.tasks_enabled and api in (None, "tasks"):
        result.append(
            ROOT + ("tasks.readonly" if settings.tasks_read_only else "tasks")
        )
    return [*result, ROOT + "userinfo.email", "openid"] if result else []


class Google:
    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.Lock()
        with database(settings.control_db_path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS oauth (service TEXT PRIMARY KEY, encrypted BLOB NOT NULL)"
            )

    def cipher(self):
        key = self.settings.google_token_encryption_key.get_secret_value()
        if not key:
            raise RuntimeError("Укажите GOOGLE_TOKEN_ENCRYPTION_KEY.")
        return Fernet(key.encode())

    def _save(self, credentials):
        with database(self.settings.control_db_path) as db:
            db.execute(
                "INSERT OR REPLACE INTO oauth VALUES ('google',?)",
                (self.cipher().encrypt(credentials.to_json().encode()),),
            )

    def credentials(self, *, api=None):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        cfg = self.settings
        with self.lock:
            with database(cfg.control_db_path) as db:
                row = db.execute(
                    "SELECT encrypted FROM oauth WHERE service='google'"
                ).fetchone()
            if row is None:
                raise GoogleAuthorizationRequired(
                    "Выполните uv run secretary auth google."
                )
            data = json.loads(self.cipher().decrypt(row[0]))
            required = scopes(cfg, api=api)
            granted = set(data.get("scopes") or ())
            if ROOT + "tasks" in granted:
                granted.add(ROOT + "tasks.readonly")
            if ROOT + "calendar.calendarlist" in granted:
                granted.add(ROOT + "calendar.calendarlist.readonly")
            if set(required) - granted:
                raise GoogleAuthorizationRequired(
                    "Не хватает разрешений Google OAuth. Выполните uv run secretary auth google."
                )
            credentials = Credentials.from_authorized_user_info(data)
            if not credentials.valid:
                request = Request()

                def bounded(*args, **kwargs):
                    kwargs["timeout"] = cfg.google_timeout_seconds
                    return request(*args, **kwargs)

                credentials.refresh(bounded)
                self._save(credentials)
            return credentials

    def service(self, name, version, *, credentials=None, scope_api=None):
        import httplib2
        from google_auth_httplib2 import AuthorizedHttp
        from googleapiclient.discovery import build

        credentials = credentials or self.credentials(api=scope_api or name)
        return build(
            name,
            version,
            http=AuthorizedHttp(
                credentials,
                http=httplib2.Http(timeout=self.settings.google_timeout_seconds),
            ),
            cache_discovery=False,
        )

    def authorize(self):
        from google_auth_oauthlib.flow import InstalledAppFlow

        cfg = self.settings
        self.cipher()
        if not (
            cfg.google_client_id
            and cfg.google_client_secret.get_secret_value()
            and cfg.google_account_email
        ):
            raise ValueError(
                "Укажите GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET и GOOGLE_ACCOUNT_EMAIL."
            )
        redirect = urlsplit(cfg.google_redirect_uri)
        if (
            redirect.scheme != "http"
            or redirect.hostname not in {"127.0.0.1", "localhost"}
            or not redirect.port
            or redirect.path not in {"", "/"}
            or redirect.query
            or redirect.fragment
        ):
            raise ValueError(
                "Используйте loopback redirect вида http://127.0.0.1:8765/."
            )
        requested = scopes(cfg)
        if not requested:
            raise ValueError("Google-сервисы отключены.")
        flow = InstalledAppFlow.from_client_config(
            {
                "installed": {
                    "client_id": cfg.google_client_id,
                    "client_secret": cfg.google_client_secret.get_secret_value(),
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": [cfg.google_redirect_uri],
                }
            },
            scopes=requested,
            autogenerate_code_verifier=True,
        )
        try:
            webbrowser.get()
            open_browser = True
        except webbrowser.Error:
            open_browser = False
        credentials = flow.run_local_server(
            host=redirect.hostname,
            port=redirect.port,
            timeout_seconds=300,
            login_hint=cfg.google_account_email,
            prompt="consent",
            open_browser=open_browser,
        )
        granted = credentials.granted_scopes or credentials.scopes or []
        if not credentials.refresh_token or set(requested) - set(granted):
            raise RuntimeError(
                "Google не выдал refresh token или все запрошенные разрешения."
            )
        account = (
            self.service("oauth2", "v2", credentials=credentials)
            .userinfo()
            .get()
            .execute()
        )
        if (
            not account.get("verified_email")
            or account.get("email", "").casefold()
            != cfg.google_account_email.casefold()
        ):
            raise RuntimeError("Выбранный аккаунт не совпадает с GOOGLE_ACCOUNT_EMAIL.")
        if cfg.gmail_enabled:
            self.service("gmail", "v1", credentials=credentials).users().getProfile(
                userId="me"
            ).execute()
        if cfg.calendar_enabled:
            self.service("calendar", "v3", credentials=credentials).calendarList().list(
                maxResults=1
            ).execute()
        if cfg.tasks_enabled:
            self.service("tasks", "v1", credentials=credentials).tasklists().list(
                maxResults=1
            ).execute()
        self._save(credentials)
