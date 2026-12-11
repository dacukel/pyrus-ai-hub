"""CSRF-защита форм Web UI (synchronizer token pattern).

Токен подписывается itsdangerous с session_secret и привязывается к
csrf_token, хранящемуся в серверной сессии пользователя (UserSession.csrf_token)
— поэтому токен, выпущенный для одной сессии, недействителен для другой, даже
если оба подписаны тем же секретом. Для анонимных страниц (/login) используется
фиксированная метка "anonymous" вместо csrf_token сессии.
"""

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

_SALT = "csrf-token"
_MAX_AGE_SECONDS = 4 * 60 * 60

ANONYMOUS_BINDING = "anonymous"


def _serializer(session_secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(session_secret, salt=_SALT)


def generate_csrf_token(session_secret: str, binding: str) -> str:
    return _serializer(session_secret).dumps(binding)


def verify_csrf_token(session_secret: str, binding: str, submitted_token: str | None) -> bool:
    if not submitted_token:
        return False
    try:
        payload = _serializer(session_secret).loads(submitted_token, max_age=_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return False
    return payload == binding
