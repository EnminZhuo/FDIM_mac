# Node Skill: M1 Clinical Fact Extraction
从自由文本病历与检查文字报告中输出紧凑候选事实（`CompactFactCandidate`）。每条 `quote` 必须逐字连续截取自原文，严禁改写或跨句拼接；严格区分 `event_time` 与 `recorded_at`、`current` 与 `historical`、`positive / negative / suspected / unknown`。
