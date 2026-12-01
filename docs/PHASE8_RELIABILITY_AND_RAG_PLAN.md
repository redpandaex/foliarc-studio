# Phase 8 · 稿件可靠性加固与 RAG / 写作体验跃升方案（Batch A → Batch B）

> **执行顺序**：严格按 **Batch A（止损与核心可靠性）→ Batch B（AI 写作观感与 RAG 召回跃升）** 两阶段推进；每阶段均先过全量自动化测试与生产构建，再重建受影响容器并验收上线。

---

## 总览与分工策略

```mermaid
flowchart LR
    A["Batch A · 止损与可靠性\n(#1 防吞字 #2 防串节\n#3 非流式槽位 #4 网关/端口加固)"] --> V1["验证 + 重编容器 + Push"]
    V1 --> B["Batch B · 写作观感与 RAG 跃升\n(#5 拆分大纲与思考 + 回退修复\n#6 真向量 Embedding + 原文引用透出)"]
    B --> V2["验证 + 重编容器 + Push"]
```

- **并行协作边界**：每一批均拆为互不冲突的 Track（前端 / Java 与 Python / Infra），避免并发改写同一文件。

---

## Batch A · 止损与核心可靠性（P0 优先）

### A1. 编辑器防吞字与切章冲突保护（#1）
- **根因**：
  - [apps/web/src/app/books/[bookId]/page.tsx](../apps/web/src/app/books/[bookId]/page.tsx) 中 `saveCurrentUnit()` 在 PUT 成功后无条件调用 `setDraftTitle(updated.title)` / `setDraftContent(updated.content)`，若请求飞行期间作者继续打字，旧响应会把新文字覆盖掉。
  - `handleSelectChapter` / `handleSelectSection` / `handleCreateChapter` / `handleCreateSection` 调用 `await saveCurrentUnit()` 时未校验返回值，遇到 `conflict`（409）或 `failed` 仍继续切章导致丢稿。
- **改动方案**：
  1. 引入单调递增的 `editRevisionRef`（每次编辑标题/正文/状态 `+1`）与串行保存锁 `inFlightSaveRef` / `pendingSaveRef`：
     - 保存发出时记录快照序号 `sentRev` 与目标单元 `(chapterId, sectionId)`；
     - 响应回来后**始终更新服务端 `version` 与目录树**；仅当 `editRevisionRef.current === sentRev` 且仍停留在同一编辑单元时才将 `saveState` 置为 `"saved"`，**绝不用旧响应覆盖更新的 `draftTitle` / `draftContent`**；
     - 若期间已有新编辑（`editRevisionRef.current > sentRev`），自动触发一次尾随保存（trailing save），保证最终落盘。
  2. 所有切章、切节、新建章/节、切换视图等入口统一走 `ensureSavedBeforeNavigate()`：
     - 若返回 `"conflict"` 或 `"failed"`，阻止切换并保留当前编辑区与冲突/错误提示条，防止静默丢稿。
- **验收**：
  - 模拟保存延迟期间连续打字：新字完整保留且最终自动续存成功；
  - 模拟保存返回 409 冲突时点击目录树其他章节：拦截切换并弹出冲突解决横幅。

### A2. 多小节模式防跨节串稿采纳（#2）
- **根因**：
  - [apps/web/src/components/ai-copilot-panel.tsx](../apps/web/src/components/ai-copilot-panel.tsx) 快照存储键与恢复查询只绑定 `chapterId`；[AgentRunService.java](../services/java/biz-java/src/main/java/studio/foliarc/biz/run/service/AgentRunService.java) 的 `listRuns(ownerId, bookId, chapterId)` 未按 `sectionId` 过滤；采纳按钮直接把生成稿写进当前打开的编辑器。
- **改动方案**：
  1. **Java 后端（`biz-java`）**：
     - `RunController` 与 `AgentRunService.listRuns(...)` 新增可选查询参数 `sectionId`（保持向后兼容：不传时返回整章任务，传了则精确匹配 `section_id`）；确认 `RunDtos.RunResponse` 返回 `sectionId`。
  2. **Web 前端（`apps/web`）**：
     - `runsApi.list` 支持透传 `sectionId`；
     - `AiCopilotPanel` 的 `sessionStorage` 快照键升级为 `unitKey = sectionId ? "${chapterId}:${sectionId}" : chapterId`（兼容读取旧键前需校验 `run.sectionId === activeSectionId`）；
     - 采纳回调 `onAdopt(text, meta)` 携带来源 `(chapterId, sectionId, selectionTask)`：`books/[bookId]/page.tsx` 写入前强校验当前激活单元与来源一致（若已切走则提示并阻止误写）；划词替换前校验 `draftContent.slice(start, end)` 与原文一致，若已手工改动则自动打开 `AiDiffReviewModal` 人工确认。
- **验收**：
  - 同章第 1 节生成 AI 稿后切到第 2 节：第 2 节面板不会恢复第 1 节草稿，也无法把第 1 节稿件误追加到第 2 节。

### A3. 非流式 AI 调用全面接入 `SlotCapabilities`（#3）
- **根因**：
  - [router.py](../services/agent-py/src/foliarc_agent/agent/router.py)（意图分类写死 `temperature=0, max_tokens=40`）、[distiller.py](../services/agent-py/src/foliarc_agent/rag/distiller.py)（手拼 `temperature=0.2, max_tokens=420`）与 [ripple_engine.py](../services/agent-py/src/foliarc_agent/rag/ripple_engine.py)（手拼 `temperature=0.15`）均绕过了 Phase 7C-1 的 `resolve_slot_capabilities()`。在当前 `gemini-4-neon (HIGH)` 下极易因思考预算耗尽静默降级为正则/规则提取。
- **改动方案**：
  1. 在 [llm_client.py](../services/agent-py/src/foliarc_agent/streaming/llm_client.py) 抽出流式与非流式共用的 `build_chat_completion_payload(settings, model_alias, messages, *, max_tokens, temperature, stream, response_format=None, tools=None)`。
  2. `OpenAICompatibleStreamClient`、`IntentAndModelRouter._llm_classify`、`ChapterDistiller._call_fast_llm`、`RippleEditEngine._call_llm` 全部切换为调用该统一构造器（保留各任务各自合理的请求预算，并自动享受思考模型预算放大、`temperature` 剔除、`reasoning_effort` 收敛与 JSON Mode 决策）。
  3. 蒸馏结果结构体补充 `extraction_mode: Literal["llm", "rule_fallback"]` 及日志标记，便于观测是否发生降级。
- **验收**：
  - 新增单元测试覆盖 `router.py`、`distiller.py`、`ripple_engine.py` 在 `gemini-4-neon` + 逻辑槽位别名下发出的真实 JSON Payload（`max_tokens >= 16384`、无 `temperature`、正确 `reasoning_effort`）；`ruff` 与 `pytest` 全绿。

### A4. Nginx SSE 匹配修复 & `agent-py` 端口安全收口（#4）
- **改动方案**：
  1. [infra/nginx/nginx.conf](../infra/nginx/nginx.conf)：将第 116 行 `location ^~ /api/v1/` 改为普通前缀 `location /api/v1/`（同时保留 `location ^~ /api/v1/auth/` 高优先级），使第 82 行 `location ~ ^/api/v1/runs/[^/]+/stream$` 的 `proxy_read_timeout 3600s` 与每 IP 10 连接限制真正命中生效。
  2. [infra/docker-compose.yml](../infra/docker-compose.yml) 与 [.env.example](../.env.example)：`agent-py` 端口映射改为 `${AGENT_PY_BIND_HOST:-127.0.0.1}:${AGENT_PY_PORT:-8000}:8000`（对齐 `new-api` 加固标准）；在 [main.py](../services/agent-py/src/foliarc_agent/main.py) 启动检查中，若 `APP_ENV != "dev"` 且仍使用默认占位 `INTERNAL_SERVICE_TOKEN`，拒绝启动并给出清晰报错。
- **验收**：
  - `nginx -t` 通过，实测经 `:8088` 访问 `/api/v1/runs/.../stream`、`/api/v1/auth/...`、`/api/v1/health` 均正确命中预期规则。

---

## Batch B · 写作观感与 RAG 召回跃升（P1）

### B1. 拆分 DIRECTOR 思考摘要与实时大纲 + 修复过早关闭模型回退（#5）
- **根因**：
  - [multi_agent.py](../services/agent-py/src/foliarc_agent/agent/multi_agent.py) 中 DIRECTOR 的 `reasoning_delta` 与大纲正文都走了 `thought_delta`，导致 Gemini 4 开启 `includeThoughts` 后，英文思考摘要混入「正在构思本章大纲」实时框。
  - [router.py](../services/agent-py/src/foliarc_agent/agent/router.py) 的 `FallbackStreamClient` 只要收到任意 1 个思考 chunk 就将 `yielded_any = True`，若模型只吐思考摘要随后断流，会过早禁用 Fallback。
- **改动方案**：
  1. **后端**：`_collect_stream(..., stream_as="outline_delta")` 发出独立事件 `outline_delta`（仅承载 `content_delta`），`reasoning_delta` 继续发 `thought_delta`；`FallbackStreamClient` 改为仅在收到实质输出（`content_delta` 或 `tool_call_deltas`）时才锁定不回退。
  2. **前端**：[ai-copilot-panel.tsx](../apps/web/src/components/ai-copilot-panel.tsx) 新增 `outline_delta` 分支单独驱动「正在构思本章大纲」打字机卡片，DIRECTOR 的思考摘要归入思考折叠记录，大纲预览 100% 干净。

### B2. 接入真实 Embedding 向量 + AI 面板透出「本次参考原文」卡片（#6）
- **现状与前置确认**：
  - 目前 [embeddings.py](../services/agent-py/src/foliarc_agent/rag/embeddings.py) 支持任意 OpenAI 兼容 `/embeddings` 接口，但尚未传递可选的 `dimensions` 参数（如 `gemini-embedding-001` 默认 3072 维，传 `dimensions: 1024` 可直接原生对齐 Milvus `1024` 维，避免硬截断损失语义！）。
  - 检索器 [retriever.py](../services/agent-py/src/foliarc_agent/rag/retriever.py) 已返回 `doc_id`、`parent_chunk_id`、命中原句和 `parent_text`，但 Lorekeeper 仅把父块前 450 字截给 Writer，且未把命中原句卡片透出给前端。
- **改动方案**：
  1. **真向量接入准备（代码 + 配置模板）**：
     - 升级 `EmbeddingProvider`：支持按模型传递 `dimensions`（当配置 `EMBEDDING_SEND_DIMENSIONS=true` 或识别 `gemini-embedding` / `text-embedding-3` 时传 `dimensions: self.dim`），并保留单次异常安全降级与清晰健康状态展示（`/health` 展示 `embedding_mode` 与模型名）。
     - 在 `.env.example` 与文档中提供经 New API 接入 `gemini-embedding-001`（或硅基流动 `BAAI/bge-m3`）的配置示例；**待用户确认选哪家 Embedding 模型后**再写入 `.env` 并触发重建向量索引。
  2. **命中原句窗口优化 + 前端可展开引用卡片**：
     - Lorekeeper 改用「以命中原句为中心的上下文窗口（约 450 字）」喂给 Writer，不再盲截父块开头 450 字；
     - `tool_result` 事件附带精简结构化 `rag_citations`（`docId`、`title`、`chapterNo`、`scope`、`score`、`snippet`、`parentText`）；
     - `AiCopilotPanel` 在关系记忆细条旁新增紧凑的 `已参考 N 段设定/前文` 胶囊，点击展开轻量弹窗/折叠卡查看命中原句与父块上下文（零打扰默认视图）。

---

## 执行节奏与验收关口

| 阶段 | 包含任务 | 自动化验收 | 线上动作 |
| :--- | :--- | :--- | :--- |
| **Batch A** | #1 防吞字 · #2 防串节 · #3 非流式槽位 · #4 Nginx/端口加固 | `ruff` + `pytest`、`mvnw test`、`eslint` + `tsc` + `next build`、`nginx -t` | 重编重启 `agent-py`、`biz-java`、`web`、`gateway`，连同历史 `ed26556`/`ffe58b1` 一并 `push` |
| **Batch B** | #5 拆分大纲与思考 + 回退修复 · #6 Embedding `dimensions` 适配 + 原文引用卡片 | `ruff` + `pytest`、`eslint` + `tsc` + `next build` + 真机 SSE/RAG 抽测 | 重编重启 `agent-py`、`web`，按你选定的 Embedding 模型配置 `.env` 并验证 `/health` 切为 `remote` |
