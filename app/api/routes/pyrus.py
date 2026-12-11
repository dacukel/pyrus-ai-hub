from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.exceptions import (
    PyrusAccessDeniedError,
    PyrusAuthenticationError,
    PyrusConfigurationError,
    PyrusNotFoundError,
    PyrusRateLimitError,
    PyrusTemporaryError,
    PyrusValidationError,
)
from app.services import discovery
from app.services.preview import SourceNotFoundError, preview_source
from app.web.deps import ApiAccess, require_admin_session_api

router = APIRouter(prefix="/api/v1", tags=["pyrus"])


@router.post("/pyrus/test-connection")
async def test_connection(
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, object]:
    try:
        return await discovery.test_connection()
    except PyrusConfigurationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PyrusAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except (
        PyrusAccessDeniedError,
        PyrusRateLimitError,
        PyrusTemporaryError,
        PyrusValidationError,
    ) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/pyrus/discover")
async def discover(
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, object]:
    try:
        return await discovery.discover(db, actor="api")
    except PyrusConfigurationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PyrusAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except (
        PyrusAccessDeniedError,
        PyrusRateLimitError,
        PyrusTemporaryError,
        PyrusValidationError,
    ) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/sources/{source_id}/preview")
async def preview(
    source_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, object]:
    try:
        return await preview_source(db, source_id, actor="api")
    except SourceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PyrusConfigurationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PyrusAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except (
        PyrusAccessDeniedError,
        PyrusNotFoundError,
        PyrusRateLimitError,
        PyrusTemporaryError,
        PyrusValidationError,
    ) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
