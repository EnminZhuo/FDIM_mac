"""T5 acceptance tests: four-layer Skills registry, progressive disclosure, and SHA-256 hash."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from fdim.core.config import PROJECT_ROOT
from fdim.domain.skills import SkillsRegistry


def test_four_layer_skills_loading_and_catalog_isolation() -> None:
    """Catalog returned to Plan contains metadata only, never full problem-card bodies."""
    registry = SkillsRegistry(PROJECT_ROOT / "skills")
    assert "绝不自动写回" in registry.load_global_instructions()
    assert "PER Plan" in registry.load_node_instructions("per_plan")
    assert "胸外科" in registry.load_department_instructions("thoracic_surgery")

    catalog = registry.get_problem_card_catalog("thoracic_surgery")
    assert len(catalog) == 5
    card_ids = [item.card_id for item in catalog]
    assert card_ids == [
        "THX-PC-001",
        "THX-PC-002",
        "THX-PC-003",
        "THX-PC-004",
        "THX-PC-005",
    ]
    # Dual-lesion card explicitly declares dependencies on lesion cards
    pc3 = next(item for item in catalog if item.card_id == "THX-PC-003")
    assert pc3.depends_on_cards == ["THX-PC-001", "THX-PC-002"]
    # Catalog items have no body_markdown attribute
    assert not hasattr(pc3, "body_markdown")


def test_progressive_disclosure_loads_exact_cards_and_rejects_unknown_id() -> None:
    """Execute loads only requested card_ids with full markdown and fails fast on unknown ID."""
    registry = SkillsRegistry(PROJECT_ROOT / "skills")
    cards = registry.load_problem_cards("thoracic_surgery", ["THX-PC-001", "THX-PC-003"])
    assert [c.card_id for c in cards] == ["THX-PC-001", "THX-PC-003"]
    assert "前置强依赖" in cards[1].body_markdown
    assert len(cards[0].version_hash) == 16

    with pytest.raises(KeyError):
        registry.load_problem_cards("thoracic_surgery", ["THX-PC-999"])


def test_skills_version_hash_is_deterministic_and_change_sensitive(tmp_path: Path) -> None:
    """Any modification to a loaded Skill file must alter the SHA-256 version hash."""
    copied_skills = tmp_path / "skills"
    shutil.copytree(PROJECT_ROOT / "skills", copied_skills)

    registry = SkillsRegistry(copied_skills)
    h1 = registry.compute_version_hash(
        department="thoracic_surgery",
        node_name="m3_analyze",
        card_ids=["THX-PC-001"],
    )
    h2 = registry.compute_version_hash(
        department="thoracic_surgery",
        node_name="m3_analyze",
        card_ids=["THX-PC-001"],
    )
    assert h1 == h2
    assert len(h1) == 64

    card_path = (
        copied_skills / "department" / "thoracic_surgery" / "problem_cards" / "THX-PC-001.md"
    )
    updated = card_path.read_text(encoding="utf-8") + "\n- 新增规程修订\n"
    card_path.write_text(updated, encoding="utf-8")
    h3 = registry.compute_version_hash(
        department="thoracic_surgery",
        node_name="m3_analyze",
        card_ids=["THX-PC-001"],
    )
    assert h3 != h1
