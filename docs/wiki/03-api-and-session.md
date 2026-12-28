# 03 - API And Session

> 最后核对：2026-04-26

## 路由总览（按域）

认证与用户：

- `/api/auth/*`：注册、登录、当前用户、登出
- `/api/friends/*`：好友请求、好友列表

游戏生命周期：

- `/api/games`：创建、列表、加载、保存、删除
- `/api/games/active`：服务端“活跃游戏”恢复
- `/api/games/{id}/save-point`、`/timeline`：时间回溯存档

玩法回合：

- `/api/games/{id}/event`（SSE）/`event-sync`
- `/api/games/{id}/choice`（SSE）/`choice-sync`
- `/api/games/{id}/summary`、`/ending`

剧情改写：

- `/api/games/{id}/rewrite`、`/rewrite-stream`
- `/api/games/{id}/regenerate`、`/regenerate-stream`
- `/api/games/{id}/chat`

资产与扩展：

- `/api/images/*`：角色/物品/场景图生成、历史图、SSE 场景图事件（需认证）
- `/api/collection/*`：角色/物品/地标收集与补图（支持批量生成）
- `/api/voice-reading/*`：MiniMax 章节朗读任务、分段音频、设置与续播进度
- `/api/presets/*`：角色预设保存/加载

成就与结局：

- `/api/games/{id}/ending`：结局生成（含成就计算与人生回顾）
- `/api/achievements/*`：成就查询与徽章状态

## 人生总结

玩家每次点击「生成人生总结」时，前端向 `POST /api/games/{id}/summary` 发送 `{"weeks": null}`。切换章节不会重复发送这次请求。

- 已打开存档的页面发起人生总结和结局回顾时，通过 `X-Story-Source-Branch` 标明读者打开的分支。服务端会拒绝旧窗口的请求，只清理与数据库不一致的旧会话，保留未确认的回溯预览。旧客户端和仅凭游戏编号重开的结局页仍可省略此请求头。
- 即使新章节的正文相同，切换分支、章节或日期也会停止接收旧总结。重新读档不会自动提交人生总结。
- `null` 覆盖从开局到最近一次已提交选择的历史。尚未做出选择的当前章节不计入其中。
- 每日存档只读取当前日期之前已提交的章节。后台补写摘要或收集信息期间，已选的章节仍计入。旧版存档优先读取完整正文和选择，保留同一天的多段记录，并排除撤回章节在旧记录中的副本。
- 正整数表示最近有记录的 N 周。为兼容旧客户端，省略 `weeks` 时仍取最近 10 周。
- 服务端按时间顺序读取已结算的原文、续写、选择和转场。24,000 字符是每次调用的材料上限，历史总长度不限。单章过长也会分段。所有分段通过校验后再汇总，汇总材料过长时重复这一过程。`story_count` 按历史记录计数，同一章拆成多段也只计一次。
- 页面发送 `Prefer: respond-async`。服务端返回 202 和任务编号，页面通过 `GET /api/games/{id}/summary/{job_id}` 查询进度。轮询不会创建新任务。某一段未通过校验时，页面提供重试入口，不会把已完成的部分作为整篇总结返回。
- 登录玩家可跨会话复用同一存档中内容和生成条件相同、再次通过校验的分段。匿名玩家可在同一会话中重试。旧客户端的单段同步请求失败时仍可获得最多四条代表性记录，部分摘录标注「历史摘录」。
- 提交和返回结果前都会核对当前存档所属用户、回溯分支和本次选择的历史。分支或历史变化时返回 409 `stale_life_summary`，任务已失效时返回 404 `life_summary_not_found`。页面提示重新读取存档，读档本身不会提交总结。暂时无法核验存档时返回 503，保留会话供重试。

## 结局与人生回顾

- 游戏结束后请求 `GET /api/games/{id}/ending`。页面同样使用异步请求头，收到 202 后通过 `GET /api/games/{id}/ending?job_id={job_id}` 只读查询。已有有效结局时可直接返回 200。
- 故事尚未结束时，结局页提供「继续故事」入口。生成中进度已变更时，页面提供「重新读取存档」入口。两者都返回本次请求对应的存档。网络或生成失败时仍可重试。
- 结局正文共用原文分段和校验逻辑。旧档某轮原文已经丢失时，可用该轮仅存的有效摘要。完全没有逐章正文时，按周、四周、年度的顺序尝试可用归档。空材料和模型拒答都不会保存为正式结局。
- 跨会话回退或改写会使旧任务失效。后台补记人物、物品和地点时，回顾卡片按同一故事的最新存档重算，正文可以复用。保存结局只会清除指向该游戏的活跃存档标记。

## Session 设计（必须理解）

内存层：

- `session_store` 以 `user_{user_id}_game_{game_id}` 作为 key。  
- 默认 4 小时过期（`SESSION_TIMEOUT`）。  
- 每个会话带 `sse_cache`（断线回放）和 `options_cache`（快速恢复）。

恢复层：

- 路由统一调用 `session_service.get_or_restore()`。
- 内存缺失时，从 DB `load_saved_game` 恢复 `GameLoop`。
- 恢复后异步检查并补齐缺失场景插画/角色图，不阻塞主请求。

## SSE 约定

- 事件生成与选项提交均支持 SSE。  
- 客户端断线后应携带 `Last-Event-ID`，服务端可重放缓存 chunk。  
- 同一游戏并发生成受锁保护；重复请求优先返回已有 event，避免重复生成。
- **SSE 场景图事件（`/api/games/{id}/scene-events`）已要求认证**，未登录返回 401。

## 前后端 API 契约同步

前端类型生成链路：

```bash
cd frontend
npm run sync:api-types
```

底层实际执行：

1. `python3 scripts/export_openapi.py` 生成 `frontend/src/types/openapi-schema.json`
2. `openapi-typescript` 生成 `frontend/src/types/api-generated.d.ts`

新增/修改后端接口后，建议在同一个 PR 内同步更新类型并补契约测试。

补充阅读：

- [06-API Call Matrix](./06-api-call-matrix.md)：前端真实调用路径与历史兼容路径对照。
