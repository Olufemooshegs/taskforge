"""Prometheus scrape endpoint."""

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.monitoring.metrics import refresh_gauges

router = APIRouter(prefix="/metrics", tags=["metrics"])


@router.get("")
async def metrics(
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Prometheus exposition format. Refresh gauges from DB on every scrape.

    This endpoint intentionally does not require the API key — it's
    expected to be scraped by Prometheus from inside the compose
    network, and Prometheus can't easily inject the header. If this
    ever gets exposed publicly, restrict via reverse proxy.
    """
    await refresh_gauges(session)
    return Response(
        content=generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )
