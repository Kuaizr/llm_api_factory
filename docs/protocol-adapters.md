# 实验：OpenAI Chat ↔ Anthropic Messages

此功能默认关闭。标准代理及现有路由协议、Factory Key 权限、熔断、用量记录和 Agent 出口保持原有语义。实验仅接受生成请求，不修改 Agent 协议，不增加公网入口。

## 在独立测试实例启用

1. 为每个方向建立一个非 `default` 试验规则组，创建只绑定该组的 Factory Key。为目标模型配置精确别名和模型映射，规则显式选中对应的上游 Key。
2. 以 Anthropic Messages 为入口时，规则暴露格式选 `message`（及需要时的 `claude_code`），目标端点的 Provider 为 `openai`，且其 URL 支持 `/v1/chat/completions`。反方向暴露 `chat`，目标端点的 Provider 为 `anthropic`，且其 URL 支持 `/v1/messages`。使用端点正常的上游鉴权字段；绑定远程 Agent 的端点仍从该 Agent 出口访问。
3. 在测试服务的环境中启用指定规则 ID。下例假设实际创建的规则 ID 是 42、43：

   ```bash
   export LLM_PROTOCOL_ADAPTER_RULES='{"42":"message->chat","43":"chat->message"}'
   ```

   设置在服务启动时读取。删除或重建规则时同步清理其配置 ID；生产环境不要复制试验规则 ID。清空设置并重启测试实例即可关闭。控制台不维护该实验开关，原有的路由测试和路由解释接口不模拟生成请求的转换。
4. 客户端仍使用 `/anthropic/v1/messages` 或 `/openai/v1/chat/completions`，下游只持有 Factory Key。规则组权限不变；实验要求匹配的规则有明确目标 Key 和模型映射。规则被启用时只尝试指定上游协议的候选，不降级到其它协议或无映射的模型。

## 支持范围

- 多轮文本、系统指令、常用生成参数，普通函数工具定义、工具调用和工具结果；同时适配非流式 JSON 与 HTTP SSE。
- 按客户端协议还原对话或流式事件；保留工具调用 ID、结束原因和上游提供的基本用量。在上游仅在最后提供 input usage 的情况下，客户端只能在流尾拿到它。上游的原生正文仍用于用量观测。
- 跨协议请求不会把下游查询参数、认证头或厂商专用头部转发给另一家上游。如果上游流中途终止或不符合已支持的事件，发送协议错误，不续写、不伪造成功终止。
- 不承诺图片、私有推理签名、厂商专用工具、严格结构化输出或其它协议扩展。需要这些能力时走原生路径。不支持的转换请求返回 400；不是把字段静默丢弃后继续执行。Responses、Gemini、跨协议服务端续聊 ID、WebSocket、模型列表与 Embeddings 不属于这一阶段。
- 开发与集成测试使用 mock upstream。另用真实 Claude Code 2.1.332 验证了 `Read` 工具往返：`ANTHROPIC_BASE_URL` 以 `/anthropic` 结尾，使用不请求推理强度的别名（测试为 `claude-3-5-haiku-20241022`），设置 `DISABLE_PROMPT_CACHING=1`，以 `--bare` 启动。试验中的上游是确定性 Chat 服务，不代表第三方模型已验证。`metadata.user_id` 属于客户端标识，不转发给 Chat；未知元数据、显式缓存控制和推理配置仍会被拒绝。

设计参考：[Magpie 的请求和事件中间层（MIT）](https://github.com/yetone/magpie/blob/c295cd4809ec27a44429383c5810875edbb19b6d/internal/gateway/ir.go)。
