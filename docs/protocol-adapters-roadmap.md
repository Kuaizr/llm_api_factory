# 跨协议适配：后续切分与验收

原生请求永远保留。按授权规则 ID 显式启用单个方向，默认关闭；所有新方向沿用目标端点的模型映射、鉴权与 Direct/Agent 出口。不携带来源查询参数或协议专有认证。转换涉及文本、普通同步函数工具、可用用量与结束状态；不是完整兼容所有厂商功能。

## Responses ↔ Chat（无状态）

- 仅标准 POST `/openai/v1/responses` 与 `/openai/v1/chat/completions`；不触及 Codex、OAuth、compact、retrieve/list/cancel、存储或 WebSocket。识别 Responses 的 `response` 暴露格式与 `responses` wire ID 的区别。
- 以完整输入历史重放，保持 `call_id`（与 `fc_` item ID 分离）；拒绝悬空、重复、缺失或未完成的调用组。普通对象函数模式、工具选择、文本与生成参数；未支持 reasoning、状态、私有工具、媒体、结构化输出和请求模板。目标 Responses 设 `store:false`，不改变原有本地日志政策。
- SSE 分成有界解帧、协议解码、按 part/call 校验的语义事件和编码；`response.created` → `response.in_progress` → 有序 item/part/delta/done → `response.completed` 或可表达的 `response.incomplete`。Responses 不发 `[DONE]`；Chat 要 finish 加 `[DONE]`。不能倒序插入已发出的内容。断流或不支持的事件没有成功终止；发送首批响应后绝不换候选。
- 验收：JSON 与 SSE 终态一致，真实 OpenAI SDK 解析，原样回传 tool output 的两轮会话，交错参数、用量、截断、非法事件、Agent/直连、关闭/无授权时的原生回归。

## Gemini GenerateContent ↔ Chat

- 先在无签名、阻塞式普通工具的明确模型映射上做 Chat→Gemini，之后才开反向；路径从可信模型映射构造，流式只添加适配器自己的 `alt=sse`。
- 原生 ID 原样保留；无 ID 的 Gemini 调用提供确定性会话内 ID，跟同批并行调用序号关联，不仅按工具名称匹配。每次请求从显式历史重建匹配，无跨请求查找表。合并同批函数结果，无法证明关联时拒绝。
- `finishReason` 加可验证的干净 SSE EOF 才算完成，等待可能晚到的用量。传输层 EOF 和转换语义统一做一次最终记录。无 `[DONE]`；权限、错误分类和失败时不重放与上一阶段一致。
- 遇到 `thoughtSignature`、不透明推理/缓存、内建工具、Live 或未定义部分参数时，不静默丢字段，不绕过供应商校验，走原生协议。

## Gemini Interactions 与余下方向

在两个新协议各自与 Chat 通过真实 SDK 及至少一个明确上游验证后，再复用语义层接入 Messages 等其余配对。Interactions 先做明确无状态形状。以 Google Gen AI Python SDK 3.6.1 为验收基线：REST 创建只处理 `model`（不处理 agent），历史使用明确的 input/steps；流事件用 `event_type` 区分 `interaction.created`、`step.start`、`step.delta`、`step.stop`、`interaction.completed` 与 `error`，不能套用旧版 `outputs` 或 `content.*` 事件。验收须确认真实 SDK 不降级为未知事件。后续才设计对话连续性：状态由 Factory Key 与隔离规则、上游模型/端点、TTL 和不可猜测的客户端句柄共同约束，禁止跨租户/上游重放。没有可验证等价语义时明确拒绝。

协议参考：[OpenAI Responses](https://developers.openai.com/api/reference/resources/responses/methods/create.md)、[Responses SSE](https://developers.openai.com/api/reference/resources/responses/streaming-events.md)、[Google GenerateContent](https://github.com/googleapis/googleapis/blob/master/google/ai/generativelanguage/v1beta/generative_service.proto)、[Magpie 中间表示](https://github.com/yetone/magpie/blob/c295cd4809ec27a44429383c5810875edbb19b6d/internal/gateway/ir.go)。
