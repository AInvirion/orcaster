"""Read-only checks of the original credential and workspace for open streams."""

import logging
from collections.abc import Awaitable, Callable

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from orcaster_server.auth.service.session import resolve_session
from orcaster_server.db import get_sessionmaker
from orcaster_server.deps import SESSION_COOKIE, WorkspaceContext
from orcaster_server.pats.deps import extract_bearer
from orcaster_server.pats.service import PatState, resolve_pat
from orcaster_server.workspaces.models import Workspace, WorkspaceMember

logger = logging.getLogger(__name__)

StreamAccessCheck = Callable[[], Awaitable[bool]]


def _stream_access(
    workspace_id: str, check_credential: Callable[[AsyncSession], Awaitable[bool]]
) -> StreamAccessCheck:
    async def check() -> bool:
        """False means access was revoked and the stream ends at this point.

        A check that cannot run is not a revocation. It raises, so the open
        response is aborted and the client sees a failed transfer. Returning
        False here would end a log download as a clean, complete-looking body.
        """
        sessionmaker = get_sessionmaker()
        if sessionmaker is None:  # impossible if a session dependency resolved
            raise RuntimeError("Database engine not initialized")
        try:
            async with sessionmaker() as db:
                if not await check_credential(db):
                    return False
                workspace = await db.scalar(
                    select(Workspace.id).where(
                        Workspace.id == workspace_id, Workspace.disabled_at.is_(None)
                    )
                )
                return workspace is not None
        except (SQLAlchemyError, TimeoutError) as exc:
            logger.warning("Aborting stream: access check failed (%s)", type(exc).__name__)
            raise

    return check


def session_stream_access(request: Request, ctx: WorkspaceContext) -> StreamAccessCheck:
    token = request.cookies.get(SESSION_COOKIE, "")
    user_id, workspace_id = ctx.user.id, ctx.workspace_id

    async def check_credential(db: AsyncSession) -> bool:
        user = await resolve_session(db, token, record_use=False)
        if user is None or user.id != user_id:
            return False
        membership = await db.scalar(
            select(WorkspaceMember.role).where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.user_id == user_id,
                WorkspaceMember.disabled_at.is_(None),
            )
        )
        return membership is not None

    return _stream_access(workspace_id, check_credential)


def pat_stream_access(request: Request, ctx: WorkspaceContext) -> StreamAccessCheck:
    token = extract_bearer(request)
    user_id, workspace_id = ctx.user.id, ctx.workspace_id

    async def check_credential(db: AsyncSession) -> bool:
        result = await resolve_pat(db, token, record_use=False)
        return (
            result.state is PatState.OK
            and result.user_id == user_id
            and result.workspace_id == workspace_id
        )

    return _stream_access(workspace_id, check_credential)
