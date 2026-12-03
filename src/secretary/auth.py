import hashlib
import hmac
import secrets
import time

from secretary.storage import database


def hash_pin(pin, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
    return f"scrypt${salt}${digest.hex()}"


def fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, settings):
        self.settings = settings
        self.path = settings.control_db_path
        with database(self.path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tokens(hash TEXT PRIMARY KEY, expires REAL);
                CREATE TABLE IF NOT EXISTS pin_attempts(at REAL NOT NULL);
            """)

    def valid(self, token):
        if not self.settings.auth_enabled:
            return True
        if not token or len(token) > 1024:
            return False
        static = self.settings.auth_bearer_token.get_secret_value()
        if static and hmac.compare_digest(token.encode(), static.encode()):
            return True
        with database(self.path) as db:
            row = db.execute(
                "SELECT 1 FROM tokens WHERE hash=? AND expires>?",
                (fingerprint(token), time.time()),
            ).fetchone()
        return row is not None

    def exchange(self, pin):
        settings = self.settings
        encoded = settings.auth_pin_hash.get_secret_value()
        if not settings.auth_allow_pin or not encoded:
            return 404, {}
        clock = time.time()
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM pin_attempts WHERE at<=?",
                (clock - settings.auth_attempt_window_seconds,),
            )
            if (
                db.execute("SELECT count(*) FROM pin_attempts").fetchone()[0]
                >= settings.auth_max_attempts
            ):
                return 429, {}
            db.execute("INSERT INTO pin_attempts VALUES (?)", (clock,))
        try:
            scheme, salt, _ = encoded.split("$")
            valid = scheme == "scrypt" and hmac.compare_digest(
                hash_pin(pin, salt), encoded
            )
        except ValueError:
            valid = False
        if not valid:
            return 401, {}
        token = secrets.token_urlsafe(32)
        with database(self.path) as db:
            db.execute("DELETE FROM tokens WHERE expires<=?", (clock,))
            db.execute(
                "INSERT INTO tokens VALUES (?,?)",
                (fingerprint(token), clock + settings.auth_token_ttl_seconds),
            )
        return 200, {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": settings.auth_token_ttl_seconds,
        }

    def revoke(self, token=None):
        with database(self.path) as db:
            if token:
                return db.execute(
                    "DELETE FROM tokens WHERE hash=?", (fingerprint(token),)
                ).rowcount
            return db.execute("DELETE FROM tokens").rowcount
