"""Account routes: GDPR data export."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, TenantDB, get_db
from app.core.ratelimit import rate_limit_user
from app.services import data_export

router = APIRouter()


@router.get(
    "/export",
    summary="Download all of your data (GDPR export)",
    response_class=StreamingResponse,
    dependencies=[Depends(rate_limit_user(3, 3600))],
)
async def export_account(
    user: CurrentUser,
    db: TenantDB,
    auth_db: Annotated[AsyncSession, Depends(get_db)],
) -> StreamingResponse:
    """Stream a zip with ``data.json`` (profile, settings, resumes, jobs, applications, usage,
    platform-session metadata; never secrets) and ``files/`` (stored resumes / cover letters)."""
    spool = await data_export.build_export(db, user)
    # Request-scoped yield dependencies are only cleaned up after the response body is sent; release
    # both pooled connections now so a slow download cannot hold them (and exhaust the pool).
    await db.close()
    await auth_db.close()
    filename = f"autoapply-export-{datetime.now(UTC):%Y-%m-%d}.zip"
    return StreamingResponse(
        data_export.iter_file(spool),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
