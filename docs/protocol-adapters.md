# 实验：五种生成协议的双向适配

OpenAI Chat Completions、OpenAI Responses、Anthropic Messages、Gemini GenerateContent 和 Gemini Interactions 共覆盖 10 个无状态配对、20 个转换方向。此功能默认关闭。标准代理及现有路由协议、Factory Key 权限、熔断、用量记录和 Agent 出口保持原有语义。实验仅接受生成请求，不修改 Agent 协议，不增加公网入口。

## 验收与部署边界

- [HTTP 矩阵测试](<../backend/tests/test_protocol_adapter_matrix.py>) 对每个方向分别验证 JSON 与 SSE，使用独立原生上游响应，检查路径、鉴权头隔离、SSE 终态和 JSON 用量。专项测试另覆盖 SDK 工具回放、Agent、原生资源与规则隔离。模拟通过不是供应商服务兼容认证。
- 实验分支不部署到生产，也不要求任何更改来保留原有直通功能。若未来做商业上游验证，先在独立实例选一个方向、一个模型、一条专用规则和短期上游凭据；先测普通文本，再测 SSE、普通函数回放、取消／断流和不受支持字段。若厂商返回差异，保持该方向关闭，不通过关闭校验兼容。
- Direct 与新版 Agent 都不会缓存上游 `Set-Cookie` 并把它附带到后续请求；已有原生请求是否能显式发送 `Cookie` 仍由原有请求头策略决定。使用绑定 Agent 的端点时，仅更新 Factory 不会更新远端 Agent；在独立验证环境中两端都要使用包含该隔离的版本。
- 多轮工具使用完整内联历史。跨协议服务端续聊仍明确拒绝；[续接设计约束](<protocol-adapter-pairs.md#跨请求续接独立于无状态适配>)不是本次上线承诺。生产原生续聊功能不经适配器。下文的专用 Claude Code 规则通过客户端携带密封状态，仍不使用服务端续聊 ID。
- 后续独立真机验收：官方 OpenAI Chat / Responses 的 `gpt-4.1-mini`，每个目标分别接其余四种入口，文本与两轮单函数合计各 16/16（JSON / SSE）；Chat ↔ Responses 并行函数另计 4/4。官方 Gemini GenerateContent 的 `gemini-2.5-flash` 文本 8/8，带签名工具响应仍明确拒绝；官方 Interactions 仅原生基线通过，目标 Anthropic 仅模拟。下方各配对的模拟测试是单独的早期验收，不代表没有后续商业覆盖。

## 在独立测试实例启用

1. 为每个方向建立一个非 `default` 试验规则组，创建只绑定该组的 Factory Key。为目标模型配置精确别名和模型映射，规则显式选中对应的上游 Key。
2. 以 Anthropic Messages 为入口时，规则暴露格式选 `message`（及需要时的 `claude_code`），目标端点的 Provider 为 `openai`，且其 URL 支持 `/v1/chat/completions`。反方向暴露 `chat`，目标端点的 Provider 为 `anthropic`，且其 URL 支持 `/v1/messages`。使用静态上游 Key 与端点的鉴权字段；配置了 OAuth 的端点不是适配候选。绑定远程 Agent 的端点仍从该 Agent 出口访问。
3. 读取管理 API 返回的实际规则 `id` 与只读 `rule_identity`，按这两项绑定转换方向。以下 ID 和身份仅作示例：

   ```bash
   export LLM_PROTOCOL_ADAPTER_RULES='{"42":{"direction":"message->chat","rule_identity":"370ad551-0400-4e0a-a445-b709c9ab7930"},"43":{"direction":"chat->message","rule_identity":"4983acff-3234-4d43-9ef0-2af497327949"}}'
   ```

   设置在服务启动时读取。实验分支旧的 `{"42":"message->chat"}` 格式不再接受；升级前应清空，或在数据库迁移后用实际新身份重配。规则身份迁移支持 SQLite 与 PostgreSQL 13+（使用内置 `gen_random_uuid()`）。编辑同一条规则不改变身份；删除重建即使复用了数字 ID，也不会继承原开关。若旧配置命中复用 ID 且来源协议相同，请求会失败，不会改走原生上游。清空设置并重启测试实例即可关闭，无须回滚数据库迁移。控制台不维护该实验开关，原有的路由测试和路由解释接口不模拟生成请求的转换。

   试验实例升级前应保留数据库备份。PostgreSQL 首次启动先创建缺失的表，再由迁移设置 `rule_identity` 的数据库默认值；已执行过身份迁移的数据库由后续迁移补齐默认值。迁移完成后，回退到旧版程序不需要撤销此字段：旧版插入规则时省略该字段，由数据库生成 UUID；已有身份保持不变。仅用 ORM 元数据建表而不执行启动迁移，不会设置该默认值。SQLite 行为不变：新版 ORM 写入 UUID，旧版程序不能在已迁移的 SQLite 库中新建规则；如需回退并继续写入，请使用升级前的备份。
4. 客户端仍使用 `/anthropic/v1/messages` 或 `/openai/v1/chat/completions`，下游只持有 Factory Key。规则组权限不变；实验要求匹配的规则有明确目标 Key 和模型映射。规则被启用时只尝试指定上游协议的候选，不降级到其它协议或无映射的模型。

## 支持范围

- 多轮文本、系统指令、常用生成参数，普通函数工具定义、工具调用和工具结果；同时适配非流式 JSON 与 HTTP SSE。
- 按客户端协议还原对话或流式事件；保留工具调用 ID、结束原因和上游提供的基本用量。在上游仅在最后提供 input usage 的情况下，客户端只能在流尾拿到它。上游的原生正文仍用于用量观测。
- 跨协议请求不会把下游查询参数、认证头或厂商专用头部转发给另一家上游。如果上游流中途终止或不符合已支持的事件，发送协议错误，不续写、不伪造成功终止。
- 不承诺图片、私有推理签名、厂商专用工具、严格结构化输出或其它协议扩展。需要这些能力时走原生路径。不支持的转换请求返回 400；不是把字段静默丢弃后继续执行。跨协议服务端续聊 ID、WebSocket、模型列表与 Embeddings 不在此转换范围内。各配对支持的字段与终态不完全相同，见下文。
- 开发与集成测试使用 mock upstream。另用真实 Claude Code 2.1.332 验证了 `Read` 工具往返：`ANTHROPIC_BASE_URL` 以 `/anthropic` 结尾，使用不请求推理强度的别名（测试为 `claude-3-5-haiku-20241022`），设置 `DISABLE_PROMPT_CACHING=1`，以 `--bare` 启动。先以确定性 Chat 服务确认协议，再在 loopback 通过 Ollama 0.17.6 的真实 `qwen2.5:3b` 完成同一轮 Read（确实读到指定文件并把工具结果送回真实模型）。这只验证该模型及配置；`qwen3:4b` 测试超时，没有通过。`metadata.user_id` 属于客户端标识，不转发给 Chat；未知元数据、显式缓存控制和推理配置仍会被拒绝。

## 实验：Responses ↔ Chat（无状态）

- 同样只为非默认、显式规则开启：`"responses->chat"` 使用 `response` 暴露，`"chat->responses"` 使用 `chat` 暴露。两者都只匹配普通 `openai` Provider，使用 `/openai/v1/responses` 或 `/openai/v1/chat/completions`。Codex、OAuth、`/responses/compact`、检索／取消与原生请求不经过此适配。
- 支持文本、普通函数工具、JSON、SSE 及能映射的 token 截断。后续轮次须传完整历史与 `function_call_output`；关联依据是 `call_id`，不是响应 ID 或 `fc_` 输出项 ID。不支持 reasoning 项、`previous_response_id`、conversation、后台任务、宿主工具或媒体。为转译后的 OpenAI 请求设置 `store:false`，并不代表日志关闭或上游零保留。
- Responses → Chat 的函数声明必须显式指定 `strict:true` 或 `strict:false`；省略或 `null` 表示自动严格模式，Chat 不能等价表达。OpenAI Python SDK 3.60.0 实测可读取转换的 Responses 流并完成第二轮回放（模拟模型上游），回传 SDK 对象时须用 `to_dict(exclude_none=True)` 去掉空的 SDK 辅助字段。反方向已用模拟 Agent 验证，真实 OpenAI Responses 上游尚未验证。

## 实验：Gemini GenerateContent ↔ Chat（无状态）

- 在专用规则上设置 `"gemini->chat"`（入口暴露 `gemini`、目标 `openai`）或 `"chat->gemini"`（入口暴露 `chat`、目标 `gemini`）。Gemini 入口只包括 `/gemini/v1` 或 `/gemini/v1beta` 下的 `/models/{alias}:generateContent` 与 `/models/{alias}:streamGenerateContent?alt=sse`。此规则不转换其它方法：Interactions 单独启用（见下文），模型列表、countTokens、embeddings 与 Live 走原生。
- Gemini endpoint 使用自己的凭据（Developer API 可设 `x-goog-api-key`、空前缀）和非路径式模型映射。目标版本按 base URL 中的 `/v1` 或 `/v1beta` 选择，未指定则用 `/v1beta`。流式只加适配器自己的 `alt=sse`；客户端查询不透传。SDK 连接 Factory 时 `base_url` 应以 `/gemini` 结尾。
- 支持常用文本与普通阻塞函数调用；并行结果按调用顺序合并。原生 ID 保留，无 ID 的调用在 Chat 输出中获得合成关联 ID，重放时根据完整请求历史还原。异步/分片 Gemini 工具参数、私有签名或思考块、厂商专用工具和无法等价的生成参数明确拒绝，须走原生路径。
- 流式需收到有效结束原因和干净 EOF，才发送协议终止；晚到用量按原生值记录。Google Gen AI Python SDK 3.6.1 已在隔离环境验证两轮工具往返；反向测试覆盖绑定 Agent、流式故障和错误 MIME。均使用模拟上游，尚未验证真实 Gemini Developer API。

## 实验：Gemini Interactions ↔ Chat（无状态）

- 为独立规则设置 `"interactions->chat"`（`gemini` 暴露、`openai` 目标）或 `"chat->interactions"`（`chat` 暴露、`gemini` 目标）。只转换创建请求：`POST /gemini/interactions`、`POST /gemini/v1beta/interactions` 或支持该方法的 `/gemini/v1/interactions`。GET、取消、删除、Live 及其它子资源依旧由原生路由处理。不同方向按现有规则约束模型和凭据；Google 目标默认 `/v1beta/interactions`。
- 两种方向均发送 `store:false`。这不会关闭 Factory 日志，也不代表上游的零保留承诺。客户端须在 `input` 中回传完整历史（`user_input`、`model_output`、`function_call`、`function_result`）；工具结果按 `call_id` 关联。`previous_interaction_id`、续传 token、后台任务、agent、宿主工具、媒体和私有思考内容不转译。无法明确映射的截断或终态返回错误。
- SSE 使用 Google Gen AI SDK 3.6.1 的 `interaction.created`、`step.*` 和 `interaction.completed` 事件。普通 `requires_action` 只有在确实包含已完成的函数调用时才转译为 Chat `tool_calls`。其他状态不会冒充成功。用官方 Python SDK 验证了类型化工具回放，用模拟 Agent 测试了反向和断流；未连接真实 Gemini 服务。
- 后续路由配对和续接许可验证见 [配对计划](<protocol-adapter-pairs.md>)。

## 实验：Anthropic Messages ↔ OpenAI Responses（无状态）

- 在专用规则中设置 `"message->responses"`（暴露 `message`、目标 `openai`）或 `"responses->message"`（暴露 `response`、目标 `anthropic`）。只接管 `POST /anthropic/v1/messages` 和 `POST /openai/v1/responses`；Codex、OAuth、`/responses/compact`、检索、取消、count_tokens 均不经过此桥。两个方向直接转换，不经 Chat 请求或上游。
- 支持常用文本、普通工具、完整对话重放、JSON 和 SSE。用 Anthropic 工具 ID ↔ Responses `call_id` 关联工具结果；Responses 输出项 ID 单独分配。Responses 目标设置 `store:false`，不是日志或零保留保证。Responses 未给上限时，Messages 目标带 `max_tokens:4096`。
- `max_tokens` 与 `incomplete/max_output_tokens` 可互转；无法安全恢复的截断工具参数、推理签名、宿主工具、服务端续聊和非空请求 `stop_sequences` 拒绝转换。若上游 Messages 已正常因 `stop_sequence` 结束，只能映射成 Responses `completed`，不能携带厂商的停止序列字段。
- Responses 客户端需为普通函数工具显式指定 `strict: true` 或 `strict: false`，因为 [OpenAI Responses 自动选择严格模式](https://developers.openai.com/api/reference/resources/responses/methods/create) 的规则无法无损转到 Anthropic。向 Anthropic 使用 `anthropic-version: 2023-06-01`。
- 以 OpenAI Python SDK 3.60.0 和 Anthropic Python SDK 2.14.0 验证了两轮流式工具回放，包括交错的同名工具增量和逆序回传的结果；另用绑定 Agent 的夹具验证 token 截断、断流和错误媒体类型。验收使用模拟上游，未验证商业端点。

### Claude Code + `gpt-6.2-sol`（可选 Responses 续传）

用同模型、同凭据在隔离实例验收：Claude Code 2.1.332 通过 `/anthropic/v1/messages` 写入、读回 SVG 并正常结束，三轮均走官方 `/v1/responses`、HTTP 200 SSE；未回退 Chat 或换模型。官方 Chat 可跑这个模型的文本，但不能完成这个模型的原生工具调用。

1. 建立独立的非 `default` 规则组（例如 `claude-sol`），只分配给使用方的 Factory Key。精确映射 `gpt-6.2-sol`，规则仅选择一个静态 OpenAI Key。端点必须 Direct 连接 `https://api.openai.com/v1`（`Authorization: Bearer`），不可配置 Agent、OAuth、出站自定义头、Cookie、URL 或请求模板。Factory 必须配置稳定的 `LLM_DATA_ENCRYPTION_KEY`。
2. 在原 `LLM_PROTOCOL_ADAPTER_RULES` 中合并此条（数字与 UUID 需换成实际规则值）：

   ```json
   {"42":{"direction":"message->responses","rule_identity":"370ad551-0400-4e0a-a445-b709c9ab7930","responses_reasoning_replay":true}}
   ```

3. Claude Code 设置 `ANTHROPIC_BASE_URL=<LMF地址>/anthropic`，`ANTHROPIC_API_KEY` 使用专用 Factory Key，`ANTHROPIC_CUSTOM_HEADERS='X-Rule-Group: claude-sol'`，选 `--model gpt-6.2-sol`。已验证的客户端设置为 `CLAUDE_CODE_DISABLE_THINKING=1`、`CLAUDE_CODE_EFFORT_LEVEL=unset`、`DISABLE_PROMPT_CACHING=1`，避免发出 Anthropic 专有选项；这不会关闭 OpenAI 上游推理。不要用会禁用工具的 `--bare` 运行工具项目。

仅支持 SSE：先完整校验官方终态及 EOF，再发送 Messages 事件，不逐 token 实时转发。请求保持 `store:false`；密封数据不写入 Factory 数据库或请求体 dump，由 Claude Code 在完整历史中携带，需避免共享含该数据的客户端日志。密封状态绑定调用方、规则、端点、上游凭据、模型及历史，24 小时过期；缺失、篡改、过期或跨路由会明确拒绝。此开关默认关闭，不会改变常规转换或原生请求。

## 实验：Anthropic Messages ↔ Gemini GenerateContent（无状态）

- 在独立规则设置 `"message->gemini"`（暴露 `message`、目标 `gemini`）或 `"gemini->message"`（暴露 `gemini`、目标 `anthropic`）。只转换 Messages、GenerateContent 和 `streamGenerateContent?alt=sse`；Gemini 版本、鉴权及别名映射同前。两个方向直接转换，不经 Chat 请求或上游。
- 支持常用文本、JSON/SSE、停止序列及普通阻塞函数工具。保留原生调用 ID；无 ID 的 Gemini 调用以合成 ID 关联，回放时按调用顺序还原原生无 ID 形状。Gemini 结果对象传给 Anthropic 时为 JSON 文本；反向普通文本放入 `{"result": ...}`。Gemini 未指定输出上限时，Messages 目标使用 `max_tokens:4096`。
- 两个方向流式都必须有有效协议终止及干净 EOF，随后才发布成功；会合并 Gemini 晚到的用量。Gemini → Messages 缺少原生总用量时会报错，不填造最终计数。截断文本保留 token 上限语义，截断的工具参数、Gemini 思考签名、部分参数、后台工具、媒体及其它无法表达的特性明确拒绝。
- Google Gen AI 3.6.1 和 Anthropic 2.14.0 的 Python SDK 都通过两轮工具回放，覆盖 Gemini 同名无 ID 并行调用及反序回传结果；模拟 Agent 覆盖错误 MIME、流终点损坏和终点之后断流。未连接真实商业上游。

## 实验：OpenAI Responses ↔ Gemini GenerateContent（无状态）

- 在独立规则设置 `"responses->gemini"`（暴露 `response`、目标 `gemini`）或 `"gemini->responses"`（暴露 `gemini`、目标 `openai`）。只转换 Responses 与 Gemini 生成请求，直接复用共享的文本／工具类型，不经 Chat。Responses 上游使用 `store:false`。
- 支持 JSON、SSE、完整历史重放、普通并行工具及文本 token 截断。Responses `call_id` 与 `fc_` 输出项 ID 分开；回放 Gemini 无 ID 调用时会移除生成的关联 ID。Responses 交错的工具增量按原输出顺序组装为 Gemini 完整参数对象。两个方向都要求有效终态、原生总用量和干净 EOF 才发布流式成功；Responses 流用原生 `response.completed` / `response.incomplete`，不接受混入 Chat 的 `[DONE]`。
- Gemini 非空 `stopSequences`、Responses 自动或严格工具校验（该方向需 `strict:false`）、服务端状态、思考签名、宿主工具和不可表示的限制明确拒绝。温度暂用已验证的 `0–1` 公共范围，不调整客户端给出的值。
- Google Gen AI 3.6.1 与 OpenAI 3.60.0 的 Python SDK 两轮工具回放通过，覆盖并行、逆序结果和 ID 还原；模拟 Agent 验证截断、错误 MIME 和终态后断流。未连接真实商业上游。

## 实验：Anthropic Messages ↔ Gemini Interactions（无状态）

- 在独立规则设置 `"message->interactions"`（暴露 `message`、目标 `gemini`）或 `"interactions->message"`（暴露 `gemini`、目标 `anthropic`）。仅转换创建和生成请求，不经 Chat。Interactions 上游使用 `store:false`；未指定输出上限时，Messages 上游使用 `max_tokens:4096`。
- 支持 JSON、SSE、常用文本、请求停止序列及普通函数工具。用 `step.id` ↔ `tool_use.id` 回放完整历史，不使用服务端续聊 ID。普通工具的 `requires_action` 映射为 Messages `tool_use`；正常完成映射为 `end_turn`。Interactions 未提供可等价表达的截断原因，不能把 `incomplete` 和 Messages `max_tokens` 假装成正常完成。
- 两个方向都等待有效终态、通过原生用量校验并确认 EOF 才报告成功；不支持签名、后台任务、宿主工具、服务端续接和其他不可表示的字段。检索、取消、删除和其他资源仍使用原生路由。
- 用 Google Gen AI 3.6.1 和 Anthropic 2.14.0 Python SDK 验证了两轮工具回放（包括同名并行）、类型化事件和用量；模拟 Agent 验证了无可映射终态、错误 MIME 和终态后断流。未连接商业上游。

## 实验：OpenAI Responses ↔ Gemini Interactions（无状态）

- 在独立规则设置 `"responses->interactions"`（暴露 `response`、目标 `gemini`）或 `"interactions->responses"`（暴露 `gemini`、目标 `openai`）。仅转换创建请求，不经 Chat。上游统一发送 `store:false`；检索、取消、删除及其它资源操作不经过此桥。
- 支持文本、JSON/SSE 和普通并行函数调用；Responses `call_id` ↔ Interactions `step.id`，与 Responses 输出项 ID 独立。历史需完整回传。Interactions 的普通工具 `requires_action` 对应带工具的 Responses `completed`。无法等价表达的 `incomplete`、停止序列、严格工具约束和服务端续聊明确拒绝。
- 两向流式均等待有效终态、经过校验的用量和干净 EOF。用 OpenAI 3.60.0 和 Google Gen AI 3.6.1 Python SDK 验证原生事件、交错工具和两轮回放；用模拟 Agent 验证晚到计数、错误 MIME 和终态后断流，未连接商业上游。

## 实验：Gemini GenerateContent ↔ Gemini Interactions（无状态）

- 在独立规则设置 `"gemini->interactions"` 或 `"interactions->gemini"`。两个方向的暴露格式和目标 Provider 都是 `gemini`，但出站路径按目标协议区分：GenerateContent 以可信模型映射构造路径，流式只添加受信的 `alt=sse`；Interactions 仅调用创建端点并发送 `store:false`。没有启用适配时，同 Provider 请求仍走原生路径。
- 支持纯文本、JSON/SSE、最多五个停止序列、普通并行函数工具。用完整历史回放；原生调用 ID 保留，无 ID 的 GenerateContent 调用在 Interactions 可使用响应范围内生成的 ID，回到 GenerateContent 时仅移除对应的生成 ID。无等价含义的截断、思考签名、后台/宿主工具或服务端续聊不会转换。
- 两向流式等待有效终态、校验用量和正常 EOF 才报告成功。Google Gen AI Python SDK 3.6.1 验证两个 API 各自两轮回放，模拟 Agent 验证晚到用量、错误 MIME 和终态后断流；未连接商业上游。

设计参考：[Magpie 的请求和事件中间层（MIT）](https://github.com/yetone/magpie/blob/c295cd4809ec27a44429383c5810875edbb19b6d/internal/gateway/ir.go)。
