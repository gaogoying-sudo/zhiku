# 自动化运行手册

更新时间：2026-07-10

用途：把重复的检查、部署、冒烟和记录动作固化，减少 Codex、agy 或其他 Agent 在机械操作上消耗 token。

## 常用命令

### 本地一键发布工具（推荐）

首次安装一次：

```bash
make install-release-tool
zhiku-release doctor
```

只查看计划，不读取密钥、不连接云端：

```bash
zhiku-release plan --keyword "本轮独有页面关键词" --sn 0105222506020185
```

明确授权上线后，一条命令完成检查、部署、重试冒烟和容器状态断言：

```bash
zhiku-release release --confirm-production --keyword "本轮独有页面关键词" --sn 0105222506020185
```

发布器具有本地锁和云端锁，检查只运行一次；本地先生成不可变部署归档并计算 SHA-256，云端核验同一归档。每次生成唯一 release ID，并在线精确核对该标记。结果写入 `~/.local/state/zhiku-release/`，记录只含分支、commit、脏文件清单、制品 SHA-256、阶段、退出码和耗时，不保存 SSH/HTTP 原始输出或密钥。只有最终 `OUTCOME: success` 才算发布完成；`deploy_failed`、`deployed_unverified`、`status_unknown` 均按失败处理。`make release` 是同一工具的兼容入口。

默认拒绝脏工作树。只有已逐项确认当前未提交改动就是本次发布内容时，才显式使用：

```bash
zhiku-release release --confirm-production --allow-dirty --keyword "本轮独有页面关键词" --sn 0105222506020185
# Make 兼容入口：
make release ZHIKU_RELEASE_ALLOW_DIRTY=1 SMOKE_KEYWORD="本轮独有页面关键词" SMOKE_SN=0105222506020185
```

### 运维预检

```bash
make ops-preflight
```

用于 PR、部署、合并前快速确认：

- 当前分支、HEAD、upstream 和 origin。
- `git status --short` 的脏文件清单。
- `deploy/frontend/index.html` 与 `deploy/frontend/app.html` 是否同步。
- 禁止跟踪的敏感/运行时路径是否进入 Git。
- 下一步建议命令。

该命令只读 Git 状态和文件同步状态，不读取 `deploy/.env` 或 `handover/01-SECRETS-AND-ACCOUNTS.md`。

### 本地检查

```bash
make check
```

等价于：

- 同步 `deploy/frontend/index.html` 到 `deploy/frontend/app.html`
- 编译检查 `deploy/backend/main.py`
- 抽取前端内联脚本到 `/tmp/zhiku-inline.js`
- 运行 `node --check`
- 删除 `/tmp/zhiku-inline.js`
- 检查敏感文件是否被 Git 跟踪

### 云端部署

```bash
make deploy
```

这是 `make release` 的兼容别名，同样进入 `zhiku-release` 的确认、脏树门禁、冒烟和状态验收；不会绕过总发布器。其内部部署阶段会：

- 自动读取本地 `handover/01-SECRETS-AND-ACCOUNTS.md` 中的 SSH 信息
- 打包 `deploy/`
- 排除 `api_cache`、`db_data`、`.env`、`._*`、`.DS_Store`、`__pycache__`
- 上传本地已经冻结并计算 SHA-256 的不可变归档，云端再次核验摘要
- 在云端完整事务锁内解包到独立 `releases/<release-id>/`，链接稳定的 `.env/api_cache/db_data`
- 先执行 `docker compose -p zhiku-dashboard build`；构建成功后才重建容器，失败时旧前端/旧 API 不变
- 容器启动后原子切换 `current` 符号链接；启动失败会尝试恢复上一版 Compose

脚本不会打印明文密码，也不会覆盖云端 `.env`；如果云端尚未配置 `.env`，部署会明确失败。

### 线上冒烟

```bash
make smoke
```

默认检查：

- 线上 HTML 可访问
- 页面包含 `appVersion`
- admin 登录接口返回 200

当线上地址仍为 HTTP 时，脚本自动通过 SSH 本地隧道访问 `127.0.0.1:8085`，管理员密码不会以明文跨越公网。

可以指定关键词和设备：

```bash
make smoke SMOKE_KEYWORD=功率诊断 SMOKE_SN=0105222506020185
```

这里的 `SMOKE_SN` 走轻量 `/api/devices/search`，只确认设备可匹配，不拉完整设备报告。完整设备报告可能很大，需要人工排障时再直接运行：

```bash
scripts/smoke_cloud.py --keyword 功率诊断 --sn 0105222506020185 --full-device
```

### 完整发布

```bash
make release SMOKE_KEYWORD=功率诊断 SMOKE_SN=0105222506020185
```

等价于：

```bash
zhiku-release release --confirm-production --keyword 功率诊断 --sn 0105222506020185
```

发布器严格顺序执行 `check → 不可变制品/SHA-256 → locked build/activate → smoke（最多 5 次）→ status`，不会使用 Make prerequisite 并行，也不依赖 Ollama。

### 云端状态

```bash
make status
```

显示：

- `docker compose ps`
- `zhiku-api` 最近 40 行日志

### 追加进度模板

```bash
make progress
```

会向 `docs/progress.md` 追加固定格式模板。完成部署后必须补齐内容。

## 总控标准发布流

子对话默认不部署。总控明确授权部署时，执行：

```bash
make ops-preflight
zhiku-release release --confirm-production --keyword "<本轮页面关键词>" --sn 0105222506020185
```

验收口径：

- 发布记录中的 `check`、`deploy`、`smoke`、`status` 必须全部通过。
- `smoke` 必须精确验证本次 release ID、线上 HTML 关键词、admin 登录和指定 SN 本身。
- `status` 必须断言 `zhiku-web`、`zhiku-api`、`zhiku-mysql` 均为健康的 `Up` 状态。
- 最终结果必须为 `success`；部署后验证失败时不会自动回滚，也不得误报成功。

部署后记录至少包含：

- 分支名和 commit SHA。
- 目标 URL 和部署时间。
- 变更文件。
- 验证命令和结果。
- 是否需要清浏览器缓存。
- 已知风险、回滚建议和未完成项。

## 子对话交付流

专项子对话完成后，不直接大改全局事实源，优先写交付摘要：

```bash
docs/subdialog-handoffs/YYYY-MM-DD-专项名-主题.md
```

总控回收时运行：

```bash
make subdialog-handoffs
```

子对话摘要必须说明：

- 锁定模块和是否触碰高冲突文件。
- 修改文件清单。
- 是否运行 `make check`。
- 是否部署；未授权时写“否”。
- 合并建议和风险。

## 本地小模型委托

本机 Ollama 可承担低风险机械总结。默认使用 `qwen2.5:3b`：

```bash
make delegate-check
make delegate-smoke SMOKE_KEYWORD=功率诊断 SMOKE_SN=0105222506020185
make delegate-status
```

或直接调用：

```bash
python3 scripts/local_agent_delegate.py --mode run --command check --task "本地检查并总结"
```

如需更强模型：

```bash
LOCAL_AGENT_MODEL=qwen3:14b make delegate-smoke SMOKE_KEYWORD=功率诊断
```

限制：

- 本地小模型只总结和执行 allowlist 命令。
- 本地小模型不允许部署或发布；生产变更只能走 `zhiku-release`。
- Codex 仍负责最终验收和安全判断。

## 给便宜 Agent 的边界

允许做：

- 运行 `make check`
- 运行 `make smoke`
- 运行 `make status`
- 根据模板补 `docs/progress.md`
- 把失败输出原样交给 Codex

不要做：

- 自行修改 `deploy/backend/main.py` 的解析器、SQL、缓存、队列逻辑
- 自行修改 `deploy/.env` 或 `handover/`
- 自行处理 SSH 密码或把敏感信息贴到聊天里
- 部署失败后盲目改核心代码

## 推荐协作方式

复杂需求由 Codex 完成核心实现。

简单发布交给自动化：

```text
1. Codex 改代码并通过 make check。
2. 用户或 Codex 在明确授权后运行 `zhiku-release release`；本地小模型不参与生产控制。
3. 如果失败，把完整错误贴回给 Codex。
4. 成功后用 make progress 追加记录。
```

## 回滚记录模板

回滚必须由总控或用户明确授权。不要用 `git reset --hard`、`git checkout --` 覆盖未知改动。

建议记录：

```markdown
### 云端回滚
- 操作人/会话：
- 触发原因：
- 异常版本/分支/commit：
- 回滚目标版本/分支/commit：
- 执行命令：
- 验证结果：
- 影响范围：
- 后续修复建议：
```

紧急恢复优先使用“已知良好 commit/分支重新部署”或“新 PR revert 后部署”，并在部署后运行 `make smoke` 和 `make status`。
