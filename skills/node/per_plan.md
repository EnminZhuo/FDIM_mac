# Node Skill: PER Plan
基于患者画像、事实摘要、五类资料 `data_status` 与科室问题卡目录索引，一次性输出 `problem_set` 与无环依赖任务图 `tasks`（仅允许调用 `M3 / M6 / M7`）。多病灶病例必须先规划各单病灶评估任务，再规划依赖它们的病灶关系综合任务。
