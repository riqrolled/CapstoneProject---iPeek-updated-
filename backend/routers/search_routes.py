import logging

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies import require_role
from database import get_db
from models import User
from schemas import AskIn, AskOut
from services.repository_qa import (
    RepositoryQAError,
    RepositoryQAInternalError,
    RepositoryQAInvalidQuery,
    repository_qa_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/search", tags=["Repository Search"])

ASK_PATH = "/search/ask"


def _error_response(error: RepositoryQAError) -> JSONResponse:
    headers = {}
    if error.retry_after_seconds is not None:
        headers["Retry-After"] = str(error.retry_after_seconds)
    return JSONResponse(
        status_code=error.status_code,
        content=error.to_payload(),
        headers=headers or None,
    )


def ask_validation_error_handler(request: Request, exc: RequestValidationError):
    """Keep Ask's 422 in the shared error shape without changing other routes."""
    if request.url.path == ASK_PATH:
        return _error_response(RepositoryQAInvalidQuery())
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@router.post("/ask", response_model=AskOut)
async def ask_repository(
    payload: AskIn,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    """Cited repository answers with bounded, request-local topic context."""
    try:
        return await repository_qa_service.ask(
            payload.query, payload.college_id, payload.year,
            current_user.id, db, context=[turn.model_dump() for turn in payload.context],
        )
    except RepositoryQAError as error:
        logger.warning("Repository Q&A error (reason=%s)", error.reason)
        return _error_response(error)
    except Exception:
        # Never expose stack traces or provider details to the caller.
        logger.error("Repository Q&A internal error (reason=internal_error)")
        return _error_response(RepositoryQAInternalError())
