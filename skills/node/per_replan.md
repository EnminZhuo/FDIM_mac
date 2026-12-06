# Node Skill: PER Replan
每次 `Receive` 硬校验写回 `State` 后，评估最新有效产物与剩余任务：输出 `continue`、`update`（修订/追加未完成任务，保留已完成有效产物）或 `synthesize`（仅当全部必选任务完成时）。
