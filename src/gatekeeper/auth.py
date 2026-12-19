import base64
import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request

from gatekeeper.storage import Storage

PASSWORD_ITERATIONS = 600_000
SESSION_SECONDS = 8 * 60 * 60


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ITERATIONS)
    return f"{PASSWORD_ITERATIONS}${salt.hex()}${derived.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    iterations, salt, expected = encoded.split("$")
    derived = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), int(iterations)
    )
    return hmac.compare_digest(derived.hex(), expected)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_for(session: str) -> str:
    """CSRF token bound to the session cookie.

    Deriving it from the HttpOnly session token lets every tab of the same
    session get the token back from GET /session, while a page from another
    origin can neither read the cookie nor the response.
    """
    digest = hmac.new(session.encode(), b"gatekeeper-csrf", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def login(storage: Storage, name: str, password: str) -> tuple[str, str] | None:
    operator = storage.get_operator(name)
    if operator is None or not operator["active"]:
        return None
    if not verify_password(password, operator["password_hash"]):
        return None
    session = secrets.token_urlsafe(32)
    csrf = csrf_for(session)
    storage.create_session(name, token_hash(session), token_hash(csrf), int(time.time()) + SESSION_SECONDS)
    return session, csrf


def current_operator(request: Request) -> dict:
    session = request.cookies.get("gatekeeper_session")
    if not session:
        raise HTTPException(status_code=401, detail="Operator session required")
    operator = request.app.state.storage.get_session(token_hash(session), int(time.time()))
    if operator is None:
        raise HTTPException(status_code=401, detail="Operator session invalid or expired")
    return operator


def require_csrf(request: Request, operator: dict) -> None:
    csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not hmac.compare_digest(token_hash(csrf), operator["csrf_hash"]):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")
