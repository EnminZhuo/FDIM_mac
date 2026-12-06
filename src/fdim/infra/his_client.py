"""Simulated upstream data-team 5-category HIS client backed by local seed cases."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fdim.core.config import PROJECT_ROOT
from fdim.core.schemas.api import AuthContext
from fdim.core.schemas.his import HISCategory


class SeedMockHISClient:
    """Implements HISUpstreamClient protocol strictly per simulated upstream HIS API contract."""

    def __init__(self, seed_cases_dir: Path | None = None) -> None:
        self._cases_dir = seed_cases_dir or (PROJECT_ROOT / "data" / "seed" / "cases")
        self._cases: dict[tuple[str, str], dict[str, Any]] = {}
        self._overrides: dict[HISCategory, tuple[int, dict[str, Any]]] = {}
        self._load_seed_cases()

    def _load_seed_cases(self) -> None:
        if not self._cases_dir.exists():
            return
        for path in sorted(self._cases_dir.glob("*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            key = (payload["patient_id"], payload["encounter_id"])
            self._cases[key] = payload

    def list_seed_cases(self) -> list[dict[str, str]]:
        """Return lightweight metadata for all loaded seed cases."""
        return [
            {
                "case_id": case["case_id"],
                "patient_id": case["patient_id"],
                "encounter_id": case["encounter_id"],
                "description": case.get("description", ""),
            }
            for case in self._cases.values()
        ]

    def inject_override(
        self,
        category: HISCategory,
        response: tuple[int, dict[str, Any]],
    ) -> None:
        """Inject a deterministic (http_status, body) override for fault/boundary testing."""
        self._overrides[category] = copy.deepcopy(response)

    def clear_overrides(self) -> None:
        """Clear all test overrides."""
        self._overrides.clear()

    async def fetch_category(
        self,
        *,
        category: HISCategory,
        patient_id: str,
        encounter_id: str,
        auth: AuthContext,
    ) -> tuple[int, dict[str, Any]]:
        """Return (http_status, raw_json_body) simulating the upstream HIS gateway."""
        if category in self._overrides:
            status_code, body = self._overrides[category]
            return status_code, copy.deepcopy(body)

        case = self._cases.get((patient_id, encounter_id))
        if case is None:
            return (
                200,
                {
                    "request_id": auth.request_id,
                    "patient_id": patient_id,
                    "encounter_id": None if category == "patient_demographics" else encounter_id,
                    "category": category,
                    "query_status": "failed",
                    "error_code": "UPSTREAM_CASE_NOT_FOUND",
                    "error_message": f"No upstream record found for {patient_id}/{encounter_id}",
                    "fetched_at": datetime.now(UTC).isoformat(),
                    "records": [],
                },
            )

        category_entry = case["responses"][category]
        body = copy.deepcopy(category_entry["body"])
        body["request_id"] = auth.request_id
        return int(category_entry["http_status"]), body
