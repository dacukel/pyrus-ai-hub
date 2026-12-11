"""GATE E.4C/E.4C.2, разделы 6/7/12: скачивание артефакта по подписанной ссылке.

Эндпоинт НЕ требует API-ключа: секретом является сам токен в ссылке —
иначе владельцу пришлось бы вводить ключ в браузере. Если ключ всё же
предъявлен и он чужой, доступ отклоняется.

СЕМАНТИКА РАСХОДОВАНИЯ (раздел 7). Первым запросом по ссылке вполне может
оказаться предпросмотр браузера или сканер безопасности, а не клик
владельца. Поэтому:

  * HEAD проверяет доступность и НЕ расходует скачивание;
  * неуспешный GET не расходует скачивание и не удаляет файл;
  * скачивание засчитывается только после того, как содержимое реально
    открыто и сверено по размеру и SHA-256;
  * удаление содержимого выполняет только уборщик по истечении TTL.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.services.artifacts import delivery

router = APIRouter(tags=["artifacts"])

#: Заголовки, общие для любого ответа этой точки. Ссылка одноразовая и
#: приватная: её не должно быть ни в кэше, ни в Referer стороннего сайта.
_SECURITY_HEADERS = {
    "Cache-Control": "private, no-store, max-age=0",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


def _presented_key_id(request: Request, db: Session) -> int | None:
    """ID ключа, если он предъявлен. Отсутствие ключа — норма, не ошибка."""
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        return None
    raw_key = header[7:].strip()
    if not raw_key:
        return None
    from app.services.auth.api_keys import verify_api_key

    row = verify_api_key(db, raw_key)
    return int(row.id) if row is not None else None


def _error(code: str, status: int) -> Response:
    # Тело не раскрывает, существовал ли артефакт: наружу идёт только код.
    return Response(
        content=f'{{"error":"{code}"}}',
        status_code=status,
        media_type="application/json",
        headers=_SECURITY_HEADERS,
    )


@router.head("/artifacts/{token}")
def head_artifact(
    token: str,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
) -> Response:
    """Доступность ссылки без расходования скачивания (раздел 7)."""
    try:
        row, content = delivery.resolve_for_download(
            db, token, presented_key_id=_presented_key_id(request, db)
        )
    except delivery.ArtifactAccessError as exc:
        db.commit()
        return _error(exc.code, exc.http_status)

    db.commit()
    return Response(
        status_code=200,
        media_type=row.content_type,
        headers={
            **_SECURITY_HEADERS,
            "Content-Disposition": delivery.content_disposition(row.file_name),
            "Content-Length": str(len(content)),
        },
    )


@router.get("/artifacts/{token}")
def download_artifact(
    token: str,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
) -> Response:
    try:
        row, content = delivery.resolve_for_download(
            db, token, presented_key_id=_presented_key_id(request, db)
        )
    except delivery.ArtifactAccessError as exc:
        # Ошибка не расходует ссылку: mark_downloaded сюда не доходит.
        db.commit()
        return _error(exc.code, exc.http_status)

    delivery.mark_downloaded(db, row)
    db.commit()
    return Response(
        content=content,
        media_type=row.content_type,
        headers={
            **_SECURITY_HEADERS,
            "Content-Disposition": delivery.content_disposition(row.file_name),
            "Content-Length": str(len(content)),
        },
    )
