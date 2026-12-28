# 生产模型发布前验收

`model-smoke` 是真实 provider 的发布前门禁，不属于普通 PR 的确定性测试。

## GitHub 配置

在仓库中创建受保护的 GitHub Environment：`model-smoke`，并配置：

- required reviewers（至少一名发布审核人）；
- `OPENAI_API_KEY`；
- `MINIMAX_API_KEY`。
- 可选独立图片凭证 `IMAGE_API_KEY`，未配置时使用 `MINIMAX_API_KEY`。

两个 key 只能放在这个 Environment 的 Secrets 中。不要写入仓库、`.env`、普通 CI 变量或 Playwright fixture。

Environment Variables 可配置 `OPENAI_BASE_URL`、`OPENAI_MODEL`、`IMAGE_API_BASE_URL`、`IMAGE_MODEL` 和 `MINIMAX_TTS_MODEL`。默认分别使用 DeepSeek API 的 `deepseek-v4-flash`、MiniMax API 的 `MiniMax-H3-Image` 和 `speech-2.8-hd`。

手动执行 `Model Smoke` 时，workflow 的运行分支/tag 必须是候选版本。可选 `ref` 输入用于校验候选 branch、tag 或 commit 与本次运行的 `head_sha` 一致，不能用于替换实际 checkout。发布事件使用 release 对应的 SHA。workflow 会显式关闭确定性故事、local image 和 local audio，并使用独立数据库、独立端口和固定合成 fixture。

## 发布流程

1. main 的 E2E 成功后，发布 workflow 先确认全部普通 CI 通过，再手动触发受保护的 `Model Smoke`。候选版本已被新 main 替代时不再触发；触发期间发生更新会被 SHA 校验拒绝。也可在候选版本上手动运行 smoke，或发布候选 release 触发它。
2. 检查 workflow 产物 `smoke-summary.json`、`model-events.jsonl`、Playwright trace 和截图。
3. 确认六个检查均通过，包括英文文本与约束、首日正文交付与读回、故事起源、图片落库与资源访问、语音落库与播放、每日世界投影落库与任务终态。首日应为 `delivery_mode=model`。
4. `Model Smoke` 成功后自动触发生产部署 workflow，重新核验同一 commit 的所有门禁。部署门禁会按 `head_sha` 查找成功的 smoke；即使手动强制部署，也必须通过同 SHA 的 smoke。部署会从 `.env.example` 同步 `MINIMAX_TTS_MODEL=speech-2.8-hd` 到生产环境。

普通 provider 重试会在报告中标记 `provider_retry_observed`。任何 fallback 都会产生 `fallback_requires_manual_confirmation`，即使最终输出成功也不能直接发布。未分类异常、空结果、非法结构、无法读取的资源、不可播放音频、超时或最终失败都会阻止发布。

## 英文短篇与截断排查

英文开篇提示要求 60–90 个词，输出上限为 512 tokens。第二个请求会带上实际开篇，要求用两句、共计不超过 40 个词续写，上限为 256 tokens。报告中的 `opening_words` 和 `continuation_words` 供核对实际篇幅。两次业务请求各自从 `continuation_index=0` 开始。

每当模型返回 `finish_reason=length`，客户端记录该次调用的上限、实际用量和 `error_kind=truncated`。允许恢复时，客户端在原有预算及截止时间内最多续写三次。续写必须以 `stop` 正常结束，预算不足或次数耗尽时不会交付残文。请按请求查看连续事件，区分恢复成功和最终失败。

```bash
jq 'select(.operation_id == "release-model-smoke:text") | {continuation_index, max_tokens, completion_tokens, finish_reason, error_kind}' model-events.jsonl
```

## 本地命令

运行环境须安装 FFmpeg（生产 Dockerfile 已包含）。smoke 在任何付费调用前生成两段本地静音 MP3，使用生产 `assemble_scenes` 完成组装并验证音频；缺少可执行文件、编码器或组装失败都会立即阻止验收。GitHub workflow 显式安装该依赖，不依赖 hosted runner 的预装软件。

语音验收通过 `StoryVoiceReadingService` 执行生产任务，覆盖 MiniMax HD scene 生成、章节组装、数据库 ready 终态、授权资源读取和音频有效性。MiniMax 生产 provider 实现了 scene 与 assemble 接口，正常章节任务不走旧的异步整章 `synthesize` 路径。旧 `t2a_async_v2` 在一次真实合成输入检查中超过 180 秒仍未完成；它不属于本验收覆盖的生产 scene 路径，超时必须报告为 timeout，不能视为成功。

每个检查及最终脱敏报告会写入 stdout。GitHub artifact 仅允许上传 `smoke-summary.json`、`model-events.jsonl`、固定合成输入页面的截图和 Playwright trace；不上传数据库、`.env` 或整个运行目录。

本地不会读取或猜测 provider secret。只有显式提供真实 key 和开关时才允许执行：

```bash
MODEL_SMOKE_ENABLED=1 \
OPENAI_API_KEY="$OPENAI_API_KEY" \
MINIMAX_API_KEY="$MINIMAX_API_KEY" \
./test.sh model-smoke
```

缺少开关、缺少真实 key 或启用了确定性/local provider 时，命令会在启动服务前失败。普通确定性验收仍使用：

```bash
./test.sh all
```

## JSONL 排查

模型事件只包含关联 ID、provider、model、阶段、重试/fallback、耗时、token usage 和低基数错误类型，不包含 prompt、response、API key 或用户故事原文。`model-events.jsonl` 是 smoke runner 的 provider 事件证据；生产 API 的同类事件位于后端 stdout JSONL 中。

```bash
# 失败、超时、限流
jq 'select(.event == "model_call" and (.outcome == "failure" or .error_kind == "timeout" or .error_kind == "rate_limit"))' backend.log

# 查找一次请求的完整 provider 链路
jq 'select(.event == "model_call" and .request_id == "REQUEST_ID")' backend.log

# 查找 fallback
jq 'select(.event == "model_call" and .fallback_from != null)' backend.log
```

`request_id` 由 API middleware 生成或透传，响应会返回 `X-Request-ID` 和 `X-Operation-ID`。SSE 与后台任务会继续携带 `operation_id`，Daily World Projection 的数据库 attempt ledger 与结构化 provider 事件可以用它们交叉核对。
