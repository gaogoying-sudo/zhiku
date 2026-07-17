# GitHub 自动化说明

更新时间：2026-06-16

仓库地址：`git@github.com:gaogoying-sudo/zhiku.git`

## 当前连通性

- 本机 SSH 到 GitHub 可用。
- 本地 `origin` 已指向该仓库。
- 远端 `main` 可 fetch / ls-remote。

## 已新增的免费自动化

新增 GitHub Actions：

```text
.github/workflows/ci.yml
```

触发方式：

- push 到 `main`
- Pull Request
- 手动 `workflow_dispatch`

检查内容：

- Python 后端语法：`python -m py_compile deploy/backend/main.py`
- 前端内联 JS：抽取 `<script>` 后 `node --check`
- 检查 `deploy/frontend/index.html` 和 `deploy/frontend/app.html` 是否一致
- 防敏感文件误入仓库：`deploy/.env`、`handover/01-SECRETS-AND-ACCOUNTS.md`、`deploy/api_cache`、`deploy/db_data`

这一步不需要 GitHub Secrets，不涉及云服务器和数据库密码，适合先免费承担机械检查。

## 暂不建议立刻做 GitHub 自动部署

原因：

- 云端部署需要 SSH/sudo 信息。
- 项目运行还依赖 `deploy/.env` 里的数据库和认证配置。
- 直接把这些密钥放 GitHub Secrets 可以做，但需要你在 GitHub 页面手工配置，且要明确权限边界。

更稳的两阶段方案：

1. 现在：GitHub 只做 CI 检查，部署仍由本机 `make release` 完成。
2. 后续：如果你愿意配置 GitHub Secrets，再加手动触发的 deploy workflow。

## 推荐日常流

开发时：

```bash
make ops-preflight
make check
```

准备推 GitHub 前：

```bash
git status --short
git add <本次确认要提交的文件>
git commit -m "..."
git push -u origin <当前分支>
```

GitHub 会自动跑 CI。CI 通过后，再由本机部署：

```bash
make release SMOKE_KEYWORD=功率诊断 SMOKE_SN=0105222506020185
```

## 分支和 PR 标准流

推荐分支命名：

```bash
codex/<专项>-<主题>
```

示例：

```bash
codex/ops-release-standard
codex/thermal-action-timeline
codex/recipe-usage-cache
```

PR 前检查：

```bash
make ops-preflight
make check
git status --short
```

提交范围：

- 只提交本轮确认过的代码、文档和脚本。
- 不提交 `deploy/.env`、`handover/01-SECRETS-AND-ACCOUNTS.md`、缓存、数据库目录、日志和原始数据。
- 前端改动必须同时包含 `deploy/frontend/index.html` 和 `deploy/frontend/app.html` 的同步结果。
- 子对话未获授权时，只交付摘要，不推 main、不合并 PR、不部署云端。

PR 描述至少包含：

```markdown
## Scope
-

## Validation
- [ ] make check
- [ ] make smoke
- [ ] make status

## Deployment
- 未部署 / 已部署：

## Risks
-

## Handoff
- 子对话摘要：
```

## 合并 main 后部署

PR 合并后由总控执行：

```bash
git fetch origin
git switch main
git pull --ff-only origin main
make ops-preflight
make check
make deploy
make smoke SMOKE_KEYWORD=<本轮关键词> SMOKE_SN=0105222506020185
make status
```

部署记录写入 `docs/progress.md`，或由子对话先写入 `docs/subdialog-handoffs/` 等总控回收。

如果 main 合并了多个子对话成果，部署前必须明确：

- 每个子对话的摘要文件。
- 是否存在同文件冲突，尤其是 `deploy/backend/main.py`、`deploy/frontend/index.html`、`deploy/frontend/app.html`。
- 每个成果的 `make check` 状态。
- 本轮统一 smoke 关键词。

## 回滚和失败记录

失败时先记录，不要临时扩大修改范围：

```markdown
### 发布失败 / 回滚记录
- 失败时间：
- 分支 / commit：
- 命令：
- 失败现象：
- 已确认未泄露敏感信息：
- 临时处置：
- 回滚目标：
- 验证：
- 下一步：
```

回滚建议：

- 优先由总控确认最后一个已知良好 commit 或已合并 PR。
- 通过新 revert commit 或明确 checkout 到已知良好版本后重新 `make deploy`，不要用破坏性 reset 覆盖工作区。
- 回滚后仍需 `make smoke` 和 `make status`。

## 如果未来要 GitHub 自动部署

需要你在 GitHub 仓库配置 Secrets：

- `ZHIKU_SSH_HOST`
- `ZHIKU_SSH_USER`
- `ZHIKU_SSH_KEY` 或 `ZHIKU_SSH_PASSWORD`
- `ZHIKU_SUDO_PASSWORD`

我更建议使用 SSH key，而不是密码。这样可以撤销、轮换，也更适合自动化。
