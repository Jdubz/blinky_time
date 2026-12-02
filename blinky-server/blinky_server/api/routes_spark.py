"""Spark Job API routes (#288, #305, #314): submit `separate` and training jobs, run the corpus
separation pass, read the ledger, receive webhooks."""

from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from ..spark import corpus
from ..spark import service as spark
from ..spark.client import NotFound, SparkError
from ..work import durable
from .deps import require_api_key

log = logging.getLogger(__name__)

router = APIRouter(prefix="/spark", tags=["spark"])


def _svc() -> spark.SparkService:
    svc = spark.get_service()
    if svc is None:
        raise HTTPException(503, spark.disabled_reason())
    return svc


class SeparateRequest(BaseModel):
    # Capped (#314): a corpus goes through /spark/corpus, which runs it in drained batches.
    files: list[str] = Field(..., min_length=1, max_length=spark.SEPARATE_BATCH_MAX)
    model_type: str = "htdemucs"
    stems: list[str] = Field(default_factory=lambda: ["drums"])
    chunk_seconds: int | None = None


async def _durably(kind: str, fn: Any, *args: Any) -> Any:
    """Run a submission as a durable workflow (#325) and wait for it: a restart part-way
    through resumes it, and the same request sent again attaches to it while it's pending."""
    from ..spark import workflows

    try:
        return await workflows.run(kind, fn, *args)
    except durable.Draining as e:
        raise HTTPException(503, str(e), headers={"Retry-After": "30"}) from e
    except durable.NotRunning as e:
        raise HTTPException(503, str(e)) from e
    except SparkError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/separate", dependencies=[Depends(require_api_key)])
async def separate(req: SeparateRequest) -> dict[str, Any]:
    from ..spark import workflows

    svc = _svc()
    try:  # a bad batch fails now, before anything is uploaded
        await asyncio.to_thread(
            svc.check_separate, req.files, req.model_type, req.stems, req.chunk_seconds
        )
    except SparkError as e:
        raise HTTPException(400, str(e)) from None
    results = await _durably(
        "separate", workflows.separate, req.files, req.model_type, req.stems, req.chunk_seconds
    )
    return {"results": results}


class TrainRequest(BaseModel):
    config: str = Field(..., description="config path inside ml-training/, e.g. configs/x.yaml")
    train_args: list[str] = Field(default_factory=list)
    prep_args: list[str] = Field(default_factory=list)
    audio_dir: str | None = "audio"
    labels_dir: str | None = None
    augment: bool = True
    memory_gb: float = Field(spark.TRAIN_MEMORY_GB, gt=0)
    label_set: str | None = Field(
        None, description="label set inside ml-training/, e.g. label_sets/adtof_v3.json"
    )


@router.post("/train", dependencies=[Depends(require_api_key)])
async def train(req: TrainRequest) -> dict[str, Any]:
    from ..spark import workflows

    _svc()
    result: dict[str, Any] = await _durably("train", workflows.train, req.model_dump())
    return result


class CorpusStartRequest(BaseModel):
    model_type: str = "htdemucs"
    stems: list[str] = Field(default_factory=lambda: ["drums"])
    chunk_seconds: int | None = None
    batch: int = Field(corpus.BATCH, ge=1, le=spark.SEPARATE_BATCH_MAX)
    retry_failed: bool = False


@router.get("/corpus")
async def corpus_status() -> dict[str, Any]:
    return await asyncio.to_thread(_svc().corpus.status)


@router.post("/corpus/start", dependencies=[Depends(require_api_key)])
async def corpus_start(req: CorpusStartRequest) -> dict[str, Any]:
    """Start a pass over the corpus in the Spark's store. The first batch runs alone; the
    pass then waits in `review` for /corpus/continue."""
    svc = _svc()
    try:
        return await asyncio.to_thread(
            svc.corpus.start,
            req.model_type,
            req.stems,
            req.chunk_seconds,
            req.batch,
            req.retry_failed,
        )
    except SparkError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/corpus/continue", dependencies=[Depends(require_api_key)])
async def corpus_continue() -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_svc().corpus.resume)
    except SparkError as e:
        raise HTTPException(409, str(e)) from None


@router.post("/corpus/pause", dependencies=[Depends(require_api_key)])
async def corpus_pause() -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_svc().corpus.pause)
    except SparkError as e:
        raise HTTPException(409, str(e)) from None


@router.get("/jobs")
async def jobs() -> dict[str, Any]:
    return await asyncio.to_thread(_svc().summary)


@router.get("/artifacts/{key:path}")
async def artifact(key: str) -> RedirectResponse:
    """A stable link to an artifact the staging suite archived: redirects to a freshly signed
    URL, valid 10 minutes. Presigned URLs expire, so reports link here. The store signs its LAN
    address (the build host's SeaweedFS), so the redirect opens from the home network.

    No API key (the links open in a browser), so it signs only keys this box archived
    (``staging.is_archived``); anything else in the store is 404 here."""
    from ..testing.staging import is_archived

    if not await asyncio.to_thread(is_archived, key):
        raise HTTPException(404, "not an artifact this box archived")
    try:
        urls = await asyncio.to_thread(_svc().client.presign, [key], 600)
    except NotFound as e:
        raise HTTPException(404, str(e)) from e
    except SparkError as e:
        raise HTTPException(502, str(e)) from e
    return RedirectResponse(urls[key], status_code=307)


@router.post("/reconcile", dependencies=[Depends(require_api_key)])
async def reconcile() -> dict[str, Any]:
    svc = _svc()
    try:
        return {"counts": await asyncio.to_thread(svc.reconcile)}
    except SparkError as e:
        raise HTTPException(502, str(e)) from None


@router.post("/webhook")
async def webhook(
    body: dict[str, Any],
    authorization: str | None = Header(None),
    x_spark_delivery: str | None = Header(None),
) -> dict[str, str]:
    """The Spark's job-transition webhook (my-spark docs/architecture/webhooks.md). Authenticated
    by the shared secret, not blinky's API key; must answer 2xx within ~10 s."""
    svc = _svc()
    if svc.webhook_secret is None:
        raise HTTPException(503, "SPARK_WEBHOOK_SECRET is not set; webhooks are off")
    expected = f"Bearer {svc.webhook_secret}"
    if not authorization or not hmac.compare_digest(authorization, expected):
        raise HTTPException(401, "invalid webhook secret")
    outcome = await asyncio.to_thread(svc.on_webhook, body)
    log.info("spark webhook %s: %s", x_spark_delivery, outcome)
    return {"outcome": outcome}
