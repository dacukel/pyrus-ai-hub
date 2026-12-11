from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.clients.openai_client import OpenAIClient, OpenAIRequestError
from app.core.exceptions import OpenAIConfigurationError
from app.web.deps import ApiAccess, require_admin_session_api

router = APIRouter(prefix="/api/v1/openai", tags=["openai"])


@router.post("/test-connection")
async def test_connection(
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, object]:
    try:
        async with OpenAIClient() as client:
            return await client.test_connection()
    except OpenAIConfigurationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OpenAIRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
