"""FastAPI application assembly, dependency container, and sanitized error handlers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from fdim.api.routes import RunEventHub, router
from fdim.core.config import PROJECT_ROOT, FDIMSettings, get_settings
from fdim.core.errors import ExternalErrorCode, FDIMError
from fdim.core.protocols import HISUpstreamClient, LLMClient
from fdim.domain.evaluation import EvaluationService
from fdim.domain.harness import ContextHarness
from fdim.domain.his import HISAuthError, HISDataFetcher
from fdim.domain.m1 import M1FactExtractor
from fdim.domain.m3 import M3DiagnosticAnalyzer
from fdim.domain.m5 import M5DraftSynthesizer
from fdim.domain.m6_rag import HybridMedicalRetriever, M6AgenticRAG
from fdim.domain.m7_stub import M7ImagingStub
from fdim.domain.orchestrator import PEROrchestrator
from fdim.domain.skills import SkillsRegistry
from fdim.infra.his_client import SeedMockHISClient
from fdim.infra.llm import DeterministicMockLLM, OpenAICompatibleHTTPAdapter
from fdim.infra.persistence.database import DatabaseManager
from fdim.infra.persistence.recorder import SQLAlchemyTraceRecorder
from fdim.infra.persistence.repository import PersistenceRepository
from fdim.infra.retrieval import (
    LocalHashEmbedder,
    LocalLexicalReranker,
    load_seed_guideline_chunks,
)


@dataclass
class AppContainer:
    """Wires Layer 2 domain services with Layer 3 infra adapters."""

    settings: FDIMSettings
    db: DatabaseManager
    repository: PersistenceRepository
    recorder: SQLAlchemyTraceRecorder
    his_client: HISUpstreamClient
    llm: LLMClient
    orchestrator: PEROrchestrator
    evaluation_service: EvaluationService
    event_hub: RunEventHub
    background_tasks: set[asyncio.Task[object]] = field(default_factory=set)


def build_container(
    *,
    settings: FDIMSettings | None = None,
    llm_override: LLMClient | None = None,
    his_client_override: HISUpstreamClient | None = None,
) -> AppContainer:
    """Build dependency container from settings with optional test overrides."""
    cfg = settings or get_settings()
    db = DatabaseManager(cfg.database_url)
    repository = PersistenceRepository(db.session_factory)
    recorder = SQLAlchemyTraceRecorder(db.session_factory)

    his_client: HISUpstreamClient = his_client_override or SeedMockHISClient(
        cfg.seed_data_dir / "cases"
    )
    if llm_override is not None:
        llm: LLMClient = llm_override
    elif cfg.llm_backend == "openai_compatible":
        llm = OpenAICompatibleHTTPAdapter(
            base_url=cfg.llm_base_url,
            model_name=cfg.llm_model_name,
            api_key=cfg.llm_api_key,
            connect_timeout_seconds=cfg.llm_connect_timeout_seconds,
            read_timeout_seconds=cfg.llm_read_timeout_seconds,
            max_transport_retries=cfg.llm_max_transport_retries,
        )
    else:
        llm = DeterministicMockLLM(model_name=cfg.llm_model_name)

    skills = SkillsRegistry(cfg.skills_dir)
    harness = ContextHarness(skills=skills, max_context_bytes=cfg.max_context_bytes)
    retriever = HybridMedicalRetriever(
        chunks=load_seed_guideline_chunks(
            cfg.seed_data_dir / "guidelines" / "thoracic_guidelines.json"
        ),
        embedder=LocalHashEmbedder(),
        reranker=LocalLexicalReranker(),
    )

    orchestrator = PEROrchestrator(
        his_fetcher=HISDataFetcher(
            client=his_client,
            max_transport_retries=cfg.his_max_transport_retries,
            retry_backoff_seconds=0.0,
        ),
        m1_extractor=M1FactExtractor(
            llm=llm,
            timeout_seconds=cfg.llm_wall_clock_timeout_seconds,
            max_repair_attempts=cfg.schema_max_repair_attempts,
        ),
        m3_analyzer=M3DiagnosticAnalyzer(
            llm=llm,
            harness=harness,
            timeout_seconds=cfg.llm_wall_clock_timeout_seconds,
            max_repair_attempts=cfg.schema_max_repair_attempts,
        ),
        m5_synthesizer=M5DraftSynthesizer(
            llm=llm,
            harness=harness,
            timeout_seconds=cfg.llm_wall_clock_timeout_seconds,
            max_repair_attempts=cfg.schema_max_repair_attempts,
        ),
        m6_rag=M6AgenticRAG(
            llm=llm,
            retriever=retriever,
            timeout_seconds=cfg.llm_wall_clock_timeout_seconds,
        ),
        m7_stub=M7ImagingStub(),
        harness=harness,
        skills=skills,
        llm=llm,
        recorder=recorder,
        timeout_seconds=cfg.llm_wall_clock_timeout_seconds,
        max_iterations=cfg.per_max_iterations,
        max_repair_attempts=cfg.schema_max_repair_attempts,
    )
    return AppContainer(
        settings=cfg,
        db=db,
        repository=repository,
        recorder=recorder,
        his_client=his_client,
        llm=llm,
        orchestrator=orchestrator,
        evaluation_service=EvaluationService(recorder=recorder),
        event_hub=RunEventHub(),
    )


def create_app(
    *,
    settings: FDIMSettings | None = None,
    llm_override: LLMClient | None = None,
    his_client_override: HISUpstreamClient | None = None,
) -> FastAPI:
    """Create configured FastAPI application for FDIM FM-01."""
    container = build_container(
        settings=settings,
        llm_override=llm_override,
        his_client_override=his_client_override,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await container.db.create_tables()
        yield
        for task in list(container.background_tasks):
            task.cancel()
        if container.background_tasks:
            await asyncio.gather(*container.background_tasks, return_exceptions=True)
        await container.db.dispose()

    app = FastAPI(
        title="FDIM FM-01 Clinical Diagnostic Assistant", version="0.1.0", lifespan=lifespan
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ],
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Actor-Id",
            "X-Department-Code",
            "X-Request-Id",
        ],
    )
    app.state.container = container
    app.include_router(router)

    @app.exception_handler(HISAuthError)
    async def handle_auth_error(request: Request, exc: HISAuthError) -> JSONResponse:
        req_id = request.headers.get("X-Request-Id", "req-unauth")
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "code": ExternalErrorCode.UNAUTHORIZED.value,
                "message": exc.safe_message,
                "request_id": req_id,
                "data": None,
            },
        )

    @app.exception_handler(FDIMError)
    async def handle_fdim_error(request: Request, exc: FDIMError) -> JSONResponse:
        req_id = request.headers.get("X-Request-Id", "req-err")
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "code": exc.external_code.value,
                "message": exc.safe_message,
                "request_id": req_id,
                "data": None,
            },
        )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        req_id = request.headers.get("X-Request-Id", "req-http")
        code = (
            ExternalErrorCode.NOT_FOUND.value
            if exc.status_code == 404
            else ExternalErrorCode.INVALID_REQUEST.value
        )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": code,
                "message": str(exc.detail),
                "request_id": req_id,
                "data": None,
            },
        )

    frontend_dist = PROJECT_ROOT / "frontend" / "dist"
    if frontend_dist.exists():
        app.mount("/", StaticFiles(directory=str(frontend_dist), html=True), name="frontend")

    return app
