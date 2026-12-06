"""Four-layer Skills loader with progressive problem-card disclosure and SHA-256 hashing."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fdim.core.config import PROJECT_ROOT
from fdim.core.schemas.workflow import SkillProblemCard, SkillProblemCardCatalogItem


class SkillsRegistry:
    """Loads Layer 1 (global) -> Layer 2 (node) -> Layer 3 (department) -> Layer 4 (cards)."""

    def __init__(self, skills_dir: Path | None = None) -> None:
        self._root = skills_dir or (PROJECT_ROOT / "skills")

    def load_global_instructions(self) -> str:
        """Load Layer 1 global clinical safety rules."""
        return (self._root / "global" / "clinical_safety.md").read_text(encoding="utf-8").strip()

    def load_node_instructions(self, node_name: str) -> str:
        """Load Layer 2 node-specific discipline instructions."""
        path = self._root / "node" / f"{node_name}.md"
        if not path.exists():
            raise KeyError(f"Unknown node skill: {node_name}")
        return path.read_text(encoding="utf-8").strip()

    def load_department_instructions(self, department: str) -> str:
        """Load Layer 3 department general rules."""
        path = self._root / "department" / department / "general.md"
        if not path.exists():
            raise KeyError(f"Unknown department skill: {department}")
        return path.read_text(encoding="utf-8").strip()

    def get_problem_card_catalog(self, department: str) -> list[SkillProblemCardCatalogItem]:
        """Load lightweight problem-card catalog for Plan stage ONLY (never card bodies)."""
        catalog_path = self._root / "department" / department / "problem_cards" / "catalog.json"
        if not catalog_path.exists():
            raise KeyError(f"Missing problem card catalog for department: {department}")
        raw_items = json.loads(catalog_path.read_text(encoding="utf-8"))
        return [SkillProblemCardCatalogItem.model_validate(item) for item in raw_items]

    def load_problem_cards(
        self,
        department: str,
        card_ids: list[str],
    ) -> list[SkillProblemCard]:
        """Progressively disclose full problem-card markdown by exact card_id for Execute stage."""
        catalog_by_id = {item.card_id: item for item in self.get_problem_card_catalog(department)}
        cards_dir = self._root / "department" / department / "problem_cards"
        loaded: list[SkillProblemCard] = []

        for card_id in card_ids:
            if card_id not in catalog_by_id:
                raise KeyError(f"Unknown problem card ID: {card_id}")
            meta = catalog_by_id[card_id]
            body_path = cards_dir / f"{card_id}.md"
            if not body_path.exists():
                raise FileNotFoundError(f"Missing markdown body for problem card {card_id}")
            body = body_path.read_text(encoding="utf-8").strip()
            card_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
            loaded.append(
                SkillProblemCard(
                    **meta.model_dump(),
                    body_markdown=body,
                    version_hash=card_hash,
                )
            )
        return loaded

    def compute_version_hash(
        self,
        *,
        department: str,
        node_name: str | None = None,
        card_ids: list[str] | None = None,
    ) -> str:
        """Compute deterministic SHA-256 hash across all loaded Skills layers for audit trace."""
        hasher = hashlib.sha256()
        hasher.update(b"global:")
        hasher.update(self.load_global_instructions().encode("utf-8"))

        if node_name:
            hasher.update(f"\nnode:{node_name}:".encode())
            hasher.update(self.load_node_instructions(node_name).encode("utf-8"))

        hasher.update(f"\ndept:{department}:".encode())
        hasher.update(self.load_department_instructions(department).encode("utf-8"))

        if card_ids:
            for card in self.load_problem_cards(department, sorted(set(card_ids))):
                hasher.update(f"\ncard:{card.card_id}:".encode())
                hasher.update(card.body_markdown.encode("utf-8"))
        else:
            catalog_json = json.dumps(
                [item.model_dump() for item in self.get_problem_card_catalog(department)],
                ensure_ascii=False,
                sort_keys=True,
            )
            hasher.update(b"\ncatalog:")
            hasher.update(catalog_json.encode("utf-8"))

        return hasher.hexdigest()
