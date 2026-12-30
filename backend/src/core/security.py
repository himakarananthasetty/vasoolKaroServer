import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from src.core.config import get_settings
from src.core.errors import InvalidCredentials, TokenExpired

_settings = get_settings()
_ph = PasswordHasher()


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _ph.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except Exception:
        return False


def create_access_token(user_id: str, account_type: str) -> tuple[str, int]:
    now = datetime.now(UTC)
    ttl = _settings.access_token_ttl_seconds
    payload = {
        "sub": str(user_id),
        "role": account_type,
        "typ": "access",
        "iss": _settings.jwt_issuer,
        "aud": _settings.jwt_audience,
        "iat": now,
        "exp": now + timedelta(seconds=ttl),
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, _settings.jwt_secret, algorithm=_settings.jwt_algorithm, headers={"kid": "1"}), ttl


def create_access_token_with_session(user_id: str, account_type: str, session_id) -> tuple[str, int]:
    now = datetime.now(UTC)
    ttl = _settings.access_token_ttl_seconds
    payload = {
        "sub": str(user_id),
        "role": account_type,
        "typ": "access",
        "sid": str(session_id),
        "iss": _settings.jwt_issuer,
        "aud": _settings.jwt_audience,
        "iat": now,
        "exp": now + timedelta(seconds=ttl),
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(payload, _settings.jwt_secret, algorithm=_settings.jwt_algorithm, headers={"kid": "1"}), ttl


def verify_access_token(token: str, *, allow_expired: bool = False) -> dict:
    # kid-based dual-key verification for zero-downtime rotation.
    keys = [k for k in (_settings.jwt_secret, _settings.jwt_secret_previous) if k]
    last_err: Exception | None = None
    for key in keys:
        try:
            payload = jwt.decode(
                token,
                key,
                algorithms=[_settings.jwt_algorithm],
                issuer=_settings.jwt_issuer,
                audience=_settings.jwt_audience,
                options={"verify_exp": not allow_expired},
            )
            if payload.get("typ") != "access":
                raise InvalidCredentials()
            return payload
        except InvalidCredentials:
            raise
        except jwt.ExpiredSignatureError as exc:
            # Signature was valid but the token is old: a distinguishable
            # error lets clients detect expiry and re-authenticate.
            raise TokenExpired() from exc
        except jwt.PyJWTError as exc:
            last_err = exc
    raise InvalidCredentials() from last_err


def new_refresh_token() -> tuple[str, str, datetime]:
    """Return (raw_token, sha256_hash, expires_at)."""
    raw = secrets.token_urlsafe(48)
    ttl = _settings.refresh_token_ttl_seconds
    return raw, hash_token(raw), datetime.now(UTC) + timedelta(seconds=ttl)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()
