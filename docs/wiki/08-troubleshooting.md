# 08 - Troubleshooting

> 最后核对：2026-09-28

## 1) 前端一直转圈，事件不出来

先检查：

1. 前端是否请求了 `GET /api/games/{id}/event`（不是 `/events`）。  
2. 后端日志是否出现 `Event generation already in progress`。  
3. 是否存在旧的 `gameId`（本地存储）但服务端已无该会话。

快速处理：

- 调用 `GET /api/games/active` 验证当前活跃游戏是否存在。  
- 若会话状态异常，可调用 `POST /api/games/{id}/clear-cache`。  
- 必要时保存后重开页面，触发 `session_service` 从 DB 自动恢复。

## 2) SSE 断流或重连后内容丢失

先检查：

- 请求头是否带 `Last-Event-ID`。  
- 服务端是否在事件生成前误清理了 `sse_cache`。  
- 前端是否把 `complete` 事件当成普通 chunk 处理。

定位入口：

- 前端：`frontend/src/lib/sse.ts`  
- 后端：`src/api/routers/gameplay/events.py`、`src/api/routers/gameplay/sse_helpers.py`

## 3) 登录后仍 401（尤其 iPad / Safari）

先检查：

- `auth_token` Cookie 是否被代理层转发。  
- `COOKIE_SECURE` / `COOKIE_SAMESITE` 与实际部署域名是否匹配。  
- 前端请求是否 `credentials: 'include'`。

定位入口：

- 代理：`frontend/src/app/api/[...path]/route.ts`  
- 鉴权：`src/api/deps.py`  
- Cookie 设置：`src/api/routers/auth.py`

## 4) 场景图/角色图生成失败或返回慢

先检查：

- `IMAGE_API_KEY` / `IMAGE_API_BASE_URL` / `IMAGE_MODEL` 是否配置。  
- 是否触发内容审核（`ImageContentError`）。  
- 图片存储是否可写（本地路径或 OSS 凭证）。

定位入口：

- 路由：`src/api/routers/images.py`  
- 服务：`src/services/image_service.py`  
- 存储：`src/services/image_storage.py`

### 收集面板报错或图片迟迟不出现

1. 遇到 Safari `Load failed`，先核对浏览器请求、Nginx 499 和应用完成时间。连接断开后，服务端仍可能已经保存图片或删除条目。
2. 用同一用户和存档查询图片任务。读档或更换故事起点后，旧任务会显示 `cancelled`。回到当前分支可重新生成。正在生成时可以关闭面板，重新打开后会继续查询。任务中断超过 15 分钟后，下一次查询会标记失败，不会自动发起可能付费的生成。
3. 任务成功但图片无法显示时，点“重新加载图片”重读已有文件。排查 `/api/images/file/` 的 HTTP 状态、存储路径和文件可读性。标志物兼容 `location` 与历史 `landmark` 两种记录。
4. 删除后人物再次出现时，核对存档的 `collection_exclusions` 和对应日期 `postprocessing.entities_materialized`。历史记录只用于排查，禁止根据网络错误批量重放删除。

## 5) 故事朗读生成失败或不可播放

先检查 MiniMax TTS 配置和章节任务状态：

- `MINIMAX_API_KEY` 是否配置且凭据有效。
- `GET /api/voice-reading/jobs/{job_id}` 的章节或段落是否为 `failed`。
- 音频 URL 是否仍通过同域 `/api/voice-reading/audio/*` 访问。

如果音频正常，但长段落跟不上朗读，请检查以下三点。

- 手动滚动后会暂停跟随。点「回到正在朗读」可恢复。
- 在任务响应中查看 `segments[].word_cues`。每项为 `[段内起始毫秒, 正文位置]`，位置从零开始，按 Unicode 码点计算，忽略空白、保留标点。播放整章时，先从当前播放毫秒数减去该段的 `start_ms`。单独播放某段时，直接使用段内播放时间。
- 旧录音或缺少有效时间戳的段落会按进度估算。检查 Model Smoke 报告中语音检查的 `details.word_cue_count`，确认验收样本包含有效时间戳。计数为零时，音频仍可能正常播放。

定位入口：

- 路由：`src/api/routers/voice_reading.py`
- 服务：`src/services/story_voice_reading.py`

## 6) SSE 场景图事件 401

自安全加固后，`/api/games/{id}/scene-events` 要求认证：

- 检查 `auth_token` Cookie 是否有效且未过期。  
- 检查前端请求是否携带 `credentials: 'include'`。
- 检查 Nginx 代理是否正确透传 Cookie 头。

## 7) JWT 签名失败或登录态异常

- 确认 `.env` 中 `JWT_SECRET_KEY` 已设置且不是默认值。
- 生产环境必须配置独立的密钥，已移除硬编码 fallback。
- 密钥变更后所有已签发 token 失效，用户需重新登录。

## 8) SSE 502/504 网关错误与断流

前端 SSE 连接遇到 502/504 时自动重试（指数退避，最多 3 次）：

- 检查 Nginx 网关超时设置（`proxy_read_timeout`、`proxy_connect_timeout`）。
- 检查后端服务是否健康（`/api/health`）。
- 检查 ECS 服务器资源是否耗尽（CPU/内存）。

定位入口：
- 前端：`frontend/src/lib/sse.ts`（`fetchSSEWithRetry`）
- Nginx：`nginx/ecs-nginx.conf`

## 9) 升级后旧存档加载异常

先检查：

- `PlayerState` 字段变更是否兼容旧 `state_json`。  
- 是否有默认值兜底。  
- 是否补了 DB 集成测试（历史快照读取）。

最小回归集合：

- `./test.sh contract`
- `./test.sh db`
- `./test.sh e2e`

## 10) Model Smoke 红色，但六项功能检查通过

查看 `smoke-summary.json` 的 `errors`、首日 `delivery_mode` 与工作流失败步骤。
若只有 `daily_opening_used_safe_fallback`，说明首日安全开场已交付、保存并可玩，
但模型正文没有通过质量验收，自动发布会停止；它不表示图片、TTS 或数据库都失败。
检查 [生成诊断手册](../generation-diagnostics-runbook.md) 中的初稿、修订稿与一致性记录，
确认拒稿原因。需要提前发布时遵循 [生产部署指南](../../DEPLOYMENT.md) 的例外流程。
