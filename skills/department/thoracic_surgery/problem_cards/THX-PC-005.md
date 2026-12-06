# Problem Card THX-PC-005：资料缺失与接口异常场景下的保守鉴别与待补充项核查

- **适用患者**：任一 HIS 资料类别处于 `absent` 或 `unknown` 状态，或缺乏关键病理/检验结果的住院患者。
- **分析步骤**：
  1. 严格区分 `absent`（确无该资料）与 `unknown`（上游接口故障未取到），绝不把 `unknown` 断言为“未做过检验/无病史”；
  2. 仅基于当前已验证事实给出保守鉴别参考；
  3. 将全部 `absent`、`unknown` 及缺失的关键病理/分期检查清晰汇总至 `missing_information`。
