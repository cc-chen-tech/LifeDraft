# 06 - API Call Matrix (Frontend -> Backend)

> 最后核对：2026-04-26

## 为什么要有这页

同一个仓库里同时存在：

- 页面真实在跑的调用路径（尤其 SSE）
- 历史保留/测试使用的调用方法

如果不区分，升级接口时很容易“改对了测试，改坏了线上路径”。

## 主流程真实调用（当前）

事件与选择主链路由 `frontend/src/lib/sse.ts` 驱动：

- `GET /api/games/{gameId}/event` -> 后端 `GET /api/games/{game_id}/event`
- `POST /api/games/{gameId}/choice` -> 后端 `POST /api/games/{game_id}/choice`
- `POST /api/games/{gameId}/custom-choice` -> 后端 `POST /api/games/{game_id}/custom-choice`
- `GET /api/games/{gameId}/regenerate-stream` -> 后端同名
- `POST /api/games/{gameId}/rewrite-stream` -> 后端同名

非流式回退：

- `POST /api/games/{gameId}/choice-sync`
- `POST /api/games/{gameId}/custom-choice-sync`
- `POST /api/games/{gameId}/event-sync`

人生总结、成就与结局

- `POST /api/games/{gameId}/summary` 发起人生总结，`GET /api/games/{gameId}/summary/{jobId}` 查询进度
- `GET /api/games/{gameId}/ending`
- `GET /api/games/{gameId}/ending?job_id={jobId}` 查询结局任务
- `GET /api/achievements`

## 常见模块映射

- `api.games.*` -> `/api/games/*`（创建/加载/保存/设置/结局/成就）
- `api.character.*` -> `/api/character/*`
- `api.story.*` -> `/api/games/{id}/rewrite|regenerate|chat`
- `api.images.*` -> `/api/images/*`
- `api.collection.*` -> `/api/collection/*`（含批量生成地标图）
- `api.auth.*` -> `/api/auth/*`
- `api.membership.*` -> `GET /api/membership` 和 `POST /api/membership/redeem`（[查询余额和兑换](03-api-and-session.md#会员与兑换)，不提供前台发码或确认收款接口）
- `api.voice_reading.*` -> `/api/voice-reading/*`（含 `GET/PATCH settings` 和 `POST preview`，见[朗读设置](03-api-and-session.md#朗读设置)）
- `api.achievements.*` -> `/api/achievements/*`

## 收集面板写入与断线恢复

- 在人物、物品或标志物详情里点击生成或重绘时，客户端发送 `Prefer: respond-async` 和本次操作的 `X-Operation-ID`。HTTP 202 的 `data.job_id` 用于查询 `GET /api/collection/{game_id}/image-jobs/{job_id}`。同时点击同一条目可能返回正在运行的任务编号。
- 提交后断线先查本次操作编号。若另一页面已提交相同任务，客户端可从 `GET /api/collection/{game_id}/details` 的 `pending_images` 取得共用编号。重新打开面板也会读取这些任务。收到 `succeeded` 后重新读取列表，用返回的 `image_url` 加载图片。旧客户端未发送 `Prefer` 时仍等待相同任务并取得 `data.image_id`。
- 确认读档或修改故事起点会取消旧任务。任务编号和重复请求只在原存档分支、原故事起点版本内有效。前端收到 `save_branch_superseded` 或 `story_origin_superseded` 时清空旧图片与任务进度，重新读取当前收集。
- 删除后断线或遇到 404 时重新读取完整列表。只有列表确认目标消失才关闭确认框。删除与图片生成都禁止自动重发写请求。
- 面板自动收集调用 `POST /api/collection/{game_id}/add-entities` 时带 `automatic: true`。存档的 `collection_exclusions` 记录各分类中被主动删除的名称，后续自动收集跳过它们。手动添加或勾选识别结果可恢复条目。旧存档缺少记录时按空集合处理。

## 需要特别注意的“历史/兼容”路径

`frontend/src/lib/api.ts` 中存在以下历史风格方法（当前主要见于测试）：

- `api.gameplay.generateEvent()` 使用 `/games/{id}/events`
- `api.gameplay.submitChoice()` 使用 `/games/{id}/choices`

而后端当前主路由是单数形式：

- `/api/games/{id}/event`
- `/api/games/{id}/choice`

结论：设计新功能时优先以 `lib/sse.ts` + OpenAPI 导出结果为准，不要只看 `api.ts` 某个历史方法名。

## 接口变更安全流程（推荐）

1. 先改 FastAPI 路由与 schema。  
2. 运行 `npm run sync:api-types` 同步前端类型。  
3. 对照本页检查 SSE 主链路是否受影响。  
4. 补充/更新 `frontend/src/__tests__/lib/sse.test.ts` 与契约测试。  
5. 在 PR 描述里明确“受影响调用点清单”。
