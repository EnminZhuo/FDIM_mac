"""M7 reserved imaging model interface stub (contracts.md §3.4)."""

from __future__ import annotations

from fdim.core.schemas.workflow import M7Input, M7Output


class M7ImagingStub:
    """Phase 1 reserved imaging extension; never fabricates imaging findings."""

    def run(self, request: M7Input) -> M7Output:
        """Return deterministic stub response preserving contract compatibility."""
        return M7Output(
            task_id=request.task_id,
            status="not_implemented_stub",
            message=(
                "M7影像小模型接口为本期预留能力（Stub），未执行原始影像推理，"
                "请临床结合院内PACS影像与文字检查报告复核。"
            ),
            findings=[],
        )
