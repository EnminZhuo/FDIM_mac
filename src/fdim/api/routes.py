"""FastAPI routes: POST 202, GET detail, SSE progress stream, and read-only /records."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from fdim.api.auth import extract_auth_context
from fdim.core.errors import ExternalErrorCode
from fdim.core.schemas.api import (
    ApiResponse,
    AuthContext,
    CreateDiagnosticRunRequest,
    CreateDiagnosticRunResponse,
    DiagnosticRunDetailResponse,
    HealthResponse,
    RecordDetailResponse,
    RecordsListResponse,
    SeedCasesListResponse,
    SeedCaseSummary,
    SSEEvent,
)
from fdim.core.schemas.workflow import DiagnosticDraft

AuthDep = Annotated[AuthContext, Depends(extract_auth_context)]
router = APIRouter()

_TERMINAL_EVENTS = {"draft_published", "run_failed"}


class RunEventHub:
    """In-memory per-run SSE event history + fan-out queue (post-commit publish gate)."""

    def __init__(self) -> None:
        self._history: dict[str, list[SSEEvent]] = {}
        self._queues: dict[str, list[asyncio.Queue[SSEEvent]]] = {}

    async def publish(self, event: SSEEvent) -> None:
        self._history.setdefault(event.run_id, []).append(event)
        for q in list(self._queues.get(event.run_id, [])):
            await q.put(event)

    async def stream(self, run_id: str) -> AsyncIterator[str]:
        queue: asyncio.Queue[SSEEvent] = asyncio.Queue()
        self._queues.setdefault(run_id, []).append(queue)
        seen = 0
        try:
            for past in list(self._history.get(run_id, [])):
                seen += 1
                yield f"event: {past.event_type}\ndata: {past.model_dump_json()}\n\n"
                if past.event_type in _TERMINAL_EVENTS:
                    return

            while True:
                event = await asyncio.wait_for(queue.get(), timeout=30.0)
                if seen < len(self._history.get(run_id, [])):
                    seen += 1
                yield f"event: {event.event_type}\ndata: {event.model_dump_json()}\n\n"
                if event.event_type in _TERMINAL_EVENTS:
                    return
        finally:
            if run_id in self._queues and queue in self._queues[run_id]:
                self._queues[run_id].remove(queue)


@router.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get(
    "/api/v1/seed-cases",
    response_model=ApiResponse[SeedCasesListResponse],
)
async def list_seed_cases(
    request: Request,
    auth: AuthDep,
) -> ApiResponse[SeedCasesListResponse]:
    container: Any = request.app.state.container
    items = (
        [SeedCaseSummary.model_validate(c) for c in container.his_client.list_seed_cases()]
        if hasattr(container.his_client, "list_seed_cases")
        else []
    )
    return ApiResponse(
        code=ExternalErrorCode.OK,
        message="success",
        request_id=auth.request_id,
        data=SeedCasesListResponse(items=items),
    )


@router.post(
    "/api/v1/diagnostic-runs",
    status_code=202,
    response_model=ApiResponse[CreateDiagnosticRunResponse],
)
async def create_diagnostic_run(
    body: CreateDiagnosticRunRequest,
    request: Request,
    auth: AuthDep,
) -> ApiResponse[CreateDiagnosticRunResponse]:
    container: Any = request.app.state.container
    run_id = f"RUN-{uuid.uuid4().hex[:12]}"

    await container.recorder.record_run_start(
        run_id=run_id,
        patient_id=body.patient_id,
        encounter_id=body.encounter_id,
        actor_id=auth.actor_id,
        department=body.department,
    )
    await container.event_hub.publish(
        SSEEvent(
            run_id=run_id,
            event_type="run_queued",
            timestamp=datetime.now(UTC),
            payload={"status": "queued"},
        )
    )

    task = asyncio.create_task(
        container.orchestrator.run(
            run_id=run_id,
            patient_id=body.patient_id,
            encounter_id=body.encounter_id,
            auth=auth,
            department=body.department,
            on_event=container.event_hub.publish,
        )
    )
    container.background_tasks.add(task)
    task.add_done_callback(container.background_tasks.discard)

    return ApiResponse(
        code=ExternalErrorCode.ACCEPTED,
        message="Diagnostic run accepted",
        request_id=auth.request_id,
        data=CreateDiagnosticRunResponse(
            run_id=run_id,
            status="queued",
            detail_url=f"/api/v1/diagnostic-runs/{run_id}",
            events_url=f"/api/v1/diagnostic-runs/{run_id}/events",
            record_url=f"/api/v1/records/{run_id}",
        ),
    )


@router.get(
    "/api/v1/diagnostic-runs/{run_id}",
    response_model=ApiResponse[DiagnosticRunDetailResponse],
)
async def get_diagnostic_run(
    run_id: str,
    request: Request,
    auth: AuthDep,
) -> ApiResponse[DiagnosticRunDetailResponse]:
    container: Any = request.app.state.container
    run = await container.repository.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

    # Publish gate invariant: draft is ONLY returned when run.status == "completed" and persisted
    published_draft = (
        DiagnosticDraft.model_validate(run.draft)
        if run.status == "completed" and run.draft is not None
        else None
    )
    return ApiResponse(
        code=ExternalErrorCode.OK,
        message="success",
        request_id=auth.request_id,
        data=DiagnosticRunDetailResponse(
            run_id=run.run_id,
            patient_id=run.patient_id,
            encounter_id=run.encounter_id,
            status=run.status,
            category_statuses=run.category_statuses,  # type: ignore[arg-type]
            draft=published_draft,
            error_code=run.error_code,
            error_message=run.error_message,
        ),
    )


@router.get("/api/v1/diagnostic-runs/{run_id}/events")
async def stream_diagnostic_run_events(
    run_id: str,
    request: Request,
    auth: AuthDep,
) -> StreamingResponse:
    container: Any = request.app.state.container
    run = await container.repository.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

    return StreamingResponse(
        container.event_hub.stream(run_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Request-Id": auth.request_id},
    )


@router.get(
    "/api/v1/records",
    response_model=ApiResponse[RecordsListResponse],
)
async def list_records(
    request: Request,
    auth: AuthDep,
    patient_id: Annotated[str | None, Query()] = None,
    encounter_id: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[RecordsListResponse]:
    container: Any = request.app.state.container
    data = await container.repository.list_runs(
        patient_id=patient_id,
        encounter_id=encounter_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return ApiResponse(
        code=ExternalErrorCode.OK,
        message="success",
        request_id=auth.request_id,
        data=data,
    )


@router.get(
    "/api/v1/records/{run_id}",
    response_model=ApiResponse[RecordDetailResponse],
)
async def get_record_detail(
    run_id: str,
    request: Request,
    auth: AuthDep,
) -> ApiResponse[RecordDetailResponse]:
    container: Any = request.app.state.container
    detail = await container.repository.get_record_detail(run_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"Record '{run_id}' not found")
    return ApiResponse(
        code=ExternalErrorCode.OK,
        message="success",
        request_id=auth.request_id,
        data=detail,
    )
