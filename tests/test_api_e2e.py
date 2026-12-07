"""T12 E2E API acceptance tests: 202/SSE/publish-gate/records reverse trace & auth redaction."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from fdim.api.app import create_app
from fdim.core.config import FDIMSettings
from fdim.core.errors import ExternalErrorCode, InternalErrorCode
from fdim.core.schemas.workflow import (
    DiagnosticDraft,
    DiagnosticReferenceItem,
    DraftProblemItem,
    DraftSourceItem,
    EvidenceClaimItem,
)
from fdim.infra.llm import DeterministicMockLLM


def _headers(token: str = "valid-workstation-session-token") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Actor-Id": "DOC-THX-001",
        "X-Department-Code": "THORACIC_SURGERY",
        "X-Request-Id": "req-e2e-001",
    }


def _parse_sse_events(raw_body: str) -> list[tuple[str, dict[str, object]]]:
    parsed: list[tuple[str, dict[str, object]]] = []
    for block in raw_body.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = ""
        data_json = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[len("event: ") :].strip()
            elif line.startswith("data: "):
                data_json = line[len("data: ") :].strip()
        if event_name and data_json:
            parsed.append((event_name, json.loads(data_json)))
    return parsed


async def test_health_and_auth_401_never_echoes_raw_token(tmp_path: Path) -> None:
    """GET /health returns ok; missing/invalid auth returns 401 without leaking raw tokens."""
    settings = FDIMSettings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}

            index_page = await client.get("/")
            assert index_page.status_code == 200
            assert '<div id="app"></div>' in index_page.text

            seed_cases = await client.get("/api/v1/seed-cases", headers=_headers())
            assert seed_cases.status_code == 200
            assert len(seed_cases.json()["data"]["items"]) == 4

            missing_auth = await client.post(
                "/api/v1/diagnostic-runs",
                json={"patient_id": "PAT-THX-001", "encounter_id": "ENC-THX-2026-001"},
            )
            assert missing_auth.status_code == 401
            assert missing_auth.json()["code"] == ExternalErrorCode.UNAUTHORIZED.value

            bad_secret = "invalid"
            bad_auth = await client.post(
                "/api/v1/diagnostic-runs",
                headers=_headers(token=bad_secret),
                json={"patient_id": "PAT-THX-001", "encounter_id": "ENC-THX-2026-001"},
            )
            assert bad_auth.status_code == 401
            assert "Bearer" not in bad_auth.text


async def test_e2e_dual_lesion_202_sse_draft_publish_and_records_audit(tmp_path: Path) -> None:
    """CASE-THX-002 full API flow: 202 -> SSE progress -> post-commit draft -> /records trace."""
    settings = FDIMSettings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'e2e_ok.db'}")
    app = create_app(settings=settings)
    raw_token = "super-secret-workstation-jwt-999"

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            submit = await client.post(
                "/api/v1/diagnostic-runs",
                headers=_headers(token=raw_token),
                json={
                    "patient_id": "PAT-THX-002",
                    "encounter_id": "ENC-THX-2026-002",
                    "department": "thoracic_surgery",
                },
            )
            assert submit.status_code == 202
            submit_body = submit.json()
            assert submit_body["code"] == ExternalErrorCode.ACCEPTED.value
            run_id = submit_body["data"]["run_id"]

            # Consume SSE progress stream until terminal draft_published
            sse_resp = await client.get(
                f"/api/v1/diagnostic-runs/{run_id}/events",
                headers=_headers(token=raw_token),
            )
            assert sse_resp.status_code == 200
            events = _parse_sse_events(sse_resp.text)
            event_types = [ev for ev, _ in events]
            assert "run_queued" in event_types
            assert "his_fetched" in event_types
            assert "m1_completed" in event_types
            assert "plan_created" in event_types
            assert event_types[-1] == "draft_published"
            # SSE readiness event never streams unvalidated draft body fields
            assert "summary" not in events[-1][1]["payload"]

            # Read validated 7-section draft via GET detail
            detail = await client.get(
                f"/api/v1/diagnostic-runs/{run_id}",
                headers=_headers(token=raw_token),
            )
            assert detail.status_code == 200
            detail_data = detail.json()["data"]
            assert detail_data["status"] == "completed"
            draft = detail_data["draft"]
            assert draft is not None
            assert set(draft.keys()) == {
                "summary",
                "main_problems",
                "diagnostic_references",
                "supporting_evidence",
                "contradicting_evidence",
                "missing_information",
                "sources",
            }
            assert len(draft["sources"]) >= 1

            # Verify read-only /records list and detail audit trace + zero token leakage
            rec_list = await client.get(
                "/api/v1/records",
                params={"patient_id": "PAT-THX-002"},
                headers=_headers(token=raw_token),
            )
            assert rec_list.status_code == 200
            assert rec_list.json()["data"]["total"] == 1

            rec_detail = await client.get(
                f"/api/v1/records/{run_id}",
                headers=_headers(token=raw_token),
            )
            assert rec_detail.status_code == 200
            assert raw_token not in rec_detail.text
            rec_data = rec_detail.json()["data"]
            assert rec_data["run"]["status"] == "completed"
            assert len(rec_data["steps"]) >= 6
            assert len(rec_data["usage"]) >= 4


async def test_e2e_m5_invalid_source_blocks_publish_and_records_locates_step(
    tmp_path: Path,
) -> None:
    """When M5 cites NCI-TET, SSE emits run_failed, draft stays None, and /records pinpoints M5."""
    bad_draft = DiagnosticDraft(
        summary="越界引用草稿",
        main_problems=[
            DraftProblemItem(
                problem_id="PROB-01", title="肺结节", status_summary="待查", ref_ids=["NCI-TET"]
            )
        ],
        diagnostic_references=[
            DiagnosticReferenceItem(
                diagnosis_name="肺癌待排",
                likelihood="primary",
                rationale="依据",
                ref_ids=["NCI-TET"],
            )
        ],
        supporting_evidence=[EvidenceClaimItem(claim="依据", ref_ids=["NCI-TET"])],
        contradicting_evidence=[],
        missing_information=[],
        sources=[
            DraftSourceItem(
                ref_id="NCI-TET",
                source_type="medical_evidence",
                title="内部问题卡编号",
                excerpt="非临床证据",
            )
        ],
    )
    mock_llm = DeterministicMockLLM()
    mock_llm.inject_response("m5_synthesize", bad_draft)
    mock_llm.inject_response("m5_synthesize_repair", bad_draft)

    settings = FDIMSettings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'e2e_block.db'}")
    app = create_app(settings=settings, llm_override=mock_llm)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            submit = await client.post(
                "/api/v1/diagnostic-runs",
                headers=_headers(),
                json={"patient_id": "PAT-THX-001", "encounter_id": "ENC-THX-2026-001"},
            )
            assert submit.status_code == 202
            run_id = submit.json()["data"]["run_id"]

            sse_resp = await client.get(
                f"/api/v1/diagnostic-runs/{run_id}/events",
                headers=_headers(),
            )
            events = _parse_sse_events(sse_resp.text)
            assert events[-1][0] == "run_failed"
            assert "draft_published" not in [ev for ev, _ in events]

            detail = await client.get(
                f"/api/v1/diagnostic-runs/{run_id}",
                headers=_headers(),
            )
            detail_data = detail.json()["data"]
            assert detail_data["status"] == "failed"
            assert detail_data["draft"] is None
            assert detail_data["error_code"] == InternalErrorCode.M5_INVALID_SOURCE_REFERENCE.value

            # Reverse trace via /api/v1/records/{run_id} pinpoints blocked M5 step
            rec = await client.get(f"/api/v1/records/{run_id}", headers=_headers())
            steps = rec.json()["data"]["steps"]
            blocked_m5 = [
                s for s in steps if s["node_name"] == "m5_synthesize" and s["status"] == "blocked"
            ]
            assert len(blocked_m5) == 1
            assert "NCI-TET" in blocked_m5[0]["validation_results"]["details"]["invalid_refs"]


async def test_e2e_case_004_unknown_status_propagates_without_false_absent(tmp_path: Path) -> None:
    """CASE-THX-004 end-to-end via API preserves unknown status and surfaces data_unknown item."""
    settings = FDIMSettings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'e2e_unknown.db'}")
    app = create_app(settings=settings)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            submit = await client.post(
                "/api/v1/diagnostic-runs",
                headers=_headers(),
                json={"patient_id": "PAT-THX-004", "encounter_id": "ENC-THX-2026-004"},
            )
            run_id = submit.json()["data"]["run_id"]
            await client.get(f"/api/v1/diagnostic-runs/{run_id}/events", headers=_headers())

            detail = await client.get(
                f"/api/v1/diagnostic-runs/{run_id}",
                headers=_headers(),
            )
            data = detail.json()["data"]
            assert data["status"] == "completed"
            assert data["category_statuses"]["structured_clinical_data"] == "unknown"
            assert any(
                item["reason"] == "data_unknown" for item in data["draft"]["missing_information"]
            )
