# 后续配对：先共享语义，再扩大路由

当前实验分支对已实现的转换方向逐条规则启用。补足非 Chat 方向前，不将 HTTP 请求递归发回 Factory，不串联目标供应商，也不把一种厂商的 wire JSON 当作公共中间表示。

## 共享表示与验收

- Request：有序文本段、指令角色、工具定义、工具选择、停止条件、生成参数、对话轮次及调用/结果关联。分别存放响应 ID、输出项 ID 和工具调用 ID。模型、路由、鉴权、厂商留存分别属于传输与授权层。每个目标对无法表达的字段 fail closed。
- Stream：独立的开始、文本段、工具开始／参数增量／完成、用量、终态或错误。保持真正的增量输出；只在目标协议要求原子参数对象时缓冲，显式限额。不存在可以兼容“所有”方向的 finish reason；需要逐目标声明能力。
- 迁移：用既有 Chat 配对的真实 SDK 和 wire fixture 保护输出，再实现 Messages↔Responses、Messages↔GenerateContent、Responses↔GenerateContent，最后增加与 Interactions 的配对。每一对默认关闭，至少覆盖请求／JSON／SSE、同名并行工具、截断与 late usage、无权限和原生回归。

`Messages ↔ Responses`、`Messages ↔ GenerateContent` 和 `Responses ↔ GenerateContent` 已采用这些中间类型。Gemini ID 缺失、只能原子提交工具参数和必须读到干净 EOF 的行为仍由 Gemini 适配层处理；Responses 交错块的合并不能改变原输出顺序。Responses 没有等价的停止序列请求选项，不能因为 Messages 支持就放宽这对转换。

`Messages ↔ Interactions` 已提取 Interactions 原生的有序 `steps`／`step.*` 读写边界，`Responses ↔ Interactions` 和 `GenerateContent ↔ Interactions` 均复用此边界。五种协议的 10 个无状态配对（20 个有向规则选项）现在都可显式选择。保留普通函数 `requires_action` 与正文 `completed` 的差别，不能把缺少可判定原因的 Interactions `incomplete` 转成 token 截断。服务端续接仍与这些无状态配对隔离。

## 跨请求续接（独立于无状态适配）

先验证协议原生 `previous_response_id`、`previous_interaction_id` 的端点绑定和租户规则需求，不让客户端把上游 opaque ID 当作 Factory 可跨组访问的句柄。若实现，句柄须服务端生成且不可预测；按 Factory Key ID、有效规则 ID、端点 ID、上游凭据 ID、映射模型和协议共同绑定，并限制 TTL、尺寸和每租户数量。没有验证通过的成功／明确等待客户端工具终态，不创建可续接入口。候选切换和凭据轮换不允许偷偷在不同上游重放历史。设计须明确部署多实例一致性、删除、审计和禁用行为，以及对加密思考或原生签名等不可传输内容的拒绝。

验收至少覆盖：完全不可见的其它租户句柄、规则或模型不匹配、凭据轮换、超时过期、找不到或过期时不调用上游、并发与重试、失败无句柄、显式撤销以及原生 passthrough 不回归。不为跨协议续接复用 Google 的 `continuation_token` 或 SSE `event_id`。
