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

## 同一存档内的插画

开场、当轮插画和重画沿用原接口。H3 自动按顺序接收底图（重画时）、所选主角肖像、至多 4 位配角的肖像、2 个地点、1 件物品，以及当轮之前的至多 2 张相关场景图。前情从较近的 24 张图中筛选，仅保留同一存档且剧情版本仍适用的镜头。地点优先匹配图库名称，无地点图时也可用常见地名后缀匹配旧镜头。未匹配时不强行引用。`referenced_images` 只保存实体图编号，场景编号使用独立的编号空间。

质检以相同顺序对照参考图和候选图。明确发现问题时仅使用固定的修正描述，最多重画一次。第二次仍不通过会返回 `image_quality_rejected`，允许手动重试。内容安全审核仍独立执行。质检不可用或响应不可解析时，`illustration_review` 记录 `unchecked` 并保留可用插画。预生成结果在前台使用前核对人物、地点和前情版本。

## 会员与兑换

使用 [邀请试运营](../membership.md) 时，登录后调用 `GET /api/membership` 可查看公开 ID、套餐、待兑换状态、剩余章数和有效期。只接受 `POST /api/membership/redeem` 提交当前账号的兑换码。网络重试返回最新余额和 `already_redeemed`，不重复入账。收款核对和发码仅在获授权的后端终端操作。

第一次兑换起，所有存档共用章数。正文完整保存或选中预生成的下一章时，与新章在同一事务扣除额度。生成失败、未采用的预生成、修复选项、重写和恢复旧章不扣。余额不足时返回 HTTP 402 或流内的 `CHAPTER_QUOTA_EXHAUSTED`，可以兑换后再试。弹出会员中心会停止原来的睡眠连听，续购后需手动重启连听。未加入的账号不扣章，原本独立授权的功能继续可用。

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

## 睡眠模式

例如从第 17 天开启默认的 10 天连听，听完当天后自动选择标有推荐的选项，依次听到第 26 天。共提交 9 次选择，每次都走现有的自动存档流程。最后一天保留选项交给读者。可在「朗读设置」中改为 3 天或 5 天，均从开启当天算起。

- `GET` 和 `PATCH /api/voice-reading/settings` 返回只读的 `sleep_mode_available`。后端核对有效付费卡或独立名单 `STORY_SLEEP_MEMBER_PUBLIC_IDS`。连听授权和天数只在当前游戏页面有效。重进游戏要重新开启。普通「下一章自动播放」偏好保持不变。
- 只在当前日制章节最后一段朗读自然结束后调用 `POST /api/games/{id}/choice`，附带 `sleep_mode: true`、`event_id`、`revision` 和唯一推荐项的 `option_index`。客户端通过 `X-Story-Source-Branch`、`X-Story-Source-SHA256` 绑定当前分支和故事内容。同步接口 `choice-sync` 也执行相同校验。没有权限时返回 403。版本或推荐项不匹配时拒绝推进。
- 暂停后可继续。中途关闭时读完当前章再等待手动选择。手动选择、切到历史、分支或正文变化、播放失败、没有唯一推荐项都会结束本次连听。预生成和滚动到底均不提交选择。
- 开启 `daily_world_projection_v1` 时，手动或自动选择推荐项并直接采用预生成的下一章，服务端会在存档成功后登记新章节的世界状态提取任务。重复读取选择回执不会再次登记。若登记失败，已保存的章节仍可阅读，服务端从存档重建游戏会话时会补登记。
- 如果在朗读中途失去权限，首次自动提交收到 403 和 `SLEEP_MODE_UNAVAILABLE` 后，读者可以点「返回选项」。系统只读核对存档，确认仍是同一章、同一组未选择的选项后才重新显示。重连时收到的 403 无法确定上次是否已保存，仍按原流程核对回执。

## 朗读设置

`GET /api/voice-reading/settings` 返回当前账号的 `speech_controls`。以下请求体可直接用于 `PATCH /api/voice-reading/settings`。只更新语速等其他设置时，省略 `speech_controls` 即可保留现有配置。传入空对象 `{"speech_controls": {}}` 恢复默认。

```json
{
  "speech_controls": {
    "pronunciations": [{"word": "重庆", "pinyin": "chong2 qing4"}],
    "mix_voice_id": "female-tianmei",
    "mix_percent": 30,
    "pauses": [{"after": "银行", "ms": 420}]
  }
}
```

- `POST /api/voice-reading/preview` 在上述请求体中另加顶层 `voice_id`。试听取前两条读音与第一处停顿的示例，不会保存设置或创建章节任务。
- 最多 32 条读音，每词 1 至 12 个汉字，每字一个带 1 至 5 声调数字的拼音。个人读音优先于内置常用词。只有命中当前文本的读音会传给合成服务。
- 混入比例为 1 至 99 的整数。副音色必须是可用的中文朗读音色，等于主音色或为 `null` 时不混音。多人模式中，该混音只用于旁白，自动配音的角色单独保存自己的声音组合。
- 最多 8 条停顿规则，每条指定 1 至 24 个字符和 50 至 3000 毫秒，步长为 10 毫秒。同一合成片段最多插入 8 处，跳过片段首尾和指定读音的词内位置。停顿标记只发给合成服务，读者看到的正文不变。
- 章节任务在入队时保存有效设置快照，后续改动不影响已排队的音频。音频缓存区分生效的配置，阅读进度继续使用原文定位。旧账号首次读取时使用默认设置。

### 人物配音与音色设计

`GET /api/voice-reading/cast/{game_id}` 返回存档的朗读模式、设置版本及已发言角色。角色的 `tone`、`pitch`、`mix_voice_id`、`mix_percent` 描述自动选声结果。客户端传给 `POST /api/voice-reading/preview` 的 `voice_id` 是目录中的原始音色。带上 `game_id` 和 `actor_id` 可试听角色；设置 `as_preset: true` 可单独比较未混合的基础音色。

- `PATCH /api/voice-reading/cast/{game_id}` 携带当前 `revision`，每次只改模式、一个人物的手动音色或本存档的 `design_limit`。版本过期返回 409。无权访问的存档返回 404。
- 设计默认关闭。服务端按账号返回允许的 `design_max`，读者明确确认后才接受 1 到该上限的整数，超限返回 403。传 0 停用。`design_count` 是占用的名额数，含未确认的请求。实际费用以供应商账单为准。
- `design_status` 可能为 `reserved`（已占位）、`issued`（等待首次合成）、`ready`、`unsupported` 或 `unavailable`。服务端不会返回或接受自定义音色 ID。详见[多人配音](../story-cast.md)。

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
