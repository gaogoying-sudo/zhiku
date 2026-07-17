# 智库多对话协作机制

更新时间：2026-06-16

用途：把“智库控制台管理项目”的长开发链路拆成多个专项对话，减少单个对话长时间扫描、反复部署和上下文耗尽。当前对话默认作为“总控对话”，负责拆任务、收成果、做最终验收和合并。

## 1. 基本判断

智库项目可以拆成多对话协作，但不能让每个子对话都直接改主干并部署。原因：

- `deploy/backend/main.py` 和 `deploy/frontend/index.html` 都很大，多个对话同时改同一文件容易互相覆盖。
- 云端部署会影响所有用户，必须由总控统一验收后执行。
- 只读数据库和本地结构化库涉及敏感数据与高查询成本，必须有明确边界。
- 子对话不会天然共享聊天记忆，必须靠项目内文档、分支、提交和交付摘要同步。

所以协作原则是：

- 总控对话：产品判断、架构边界、任务拆分、合并、部署、验收。
- 子对话：专项分析、局部实现、验证输出、交付摘要。
- 事实源：`docs/SHARED_CONTEXT.md`、`docs/progress.md`、本目录下的子对话交付摘要。
- 合并策略：子对话不要直接大改全局状态文档；先写交付摘要，总控统一合并。

## 2. 推荐子对话拆分

### A. 日志生命周期与结构化入库

职责：

- 日志包状态：远端、下载、解压、解析、入库、失败。
- 日志包体检、内部作业识别、匹配失败诊断。
- 后台补齐任务、状态不降级、缓存/入库血缘。

主要文件：

- `deploy/backend/main.py`
- `deploy/backend/log_semantics/`
- `docs/LOG_LIFECYCLE_CENTER.md`
- `docs/LOG_PACKAGE_DIAGNOSTICS.md`

边界：

- 不改作业热安全图表 UI。
- 不扩大 `sop_machinelog` 查询范围。
- 不直接改生产数据库。

### B. 作业温度、功率与热安全证据

职责：

- 单次作业温度、功率、能量、动作时间轴。
- android / temperature 日志对齐。
- 作业热安全分析页面、原始证据窗口。
- 温度三元组、功率 kW/kWh/kWs 口径。

主要文件：

- `deploy/backend/main.py`
- `deploy/frontend/index.html`
- `deploy/frontend/app.html`
- `docs/THERMAL_PROCESS_ANALYSIS_PRD.md`

边界：

- 不重构日志生命周期中心。
- 不新增大表，除非总控明确批准。
- 不把候选风险写成事故结论。

### C. 菜谱资源、菜谱安全清洗与热物性库

职责：

- 菜谱原始数据清洗、步骤/配料/资源归类。
- 四条菜谱安全规则、详情页、复核状态。
- 热物性库、食材分类、比热容、燃烧参考数据。
- 菜谱与设备/客户/生产次数关联。

主要文件：

- `deploy/backend/main.py`
- `deploy/frontend/index.html`
- `deploy/frontend/app.html`
- `docs/THERMAL_INGREDIENT_KNOWLEDGE_BASE.md`

边界：

- 不一次性无边界扫描公司只读库。
- 不提交原始 Excel。
- 不把工程估算参数当成最终安全阈值。

### D. 数据底座、缓存、预聚合与导出审计

职责：

- 本地 MySQL 分析表、缓存表、预聚合表。
- 高成本查询异步任务、参数哈希、结果复用。
- Excel/CSV 导出、审计台账、缓存清理。
- 本地结构化库与源库血缘对账。

主要文件：

- `deploy/backend/main.py`
- `docs/BUSINESS_DATA_FLOW_2026-05-29.md`
- `docs/LOG_EVIDENCE_LAYER.md`
- `output/` 下的对账结果

边界：

- 不直接改 UI 主流程，除非总控分配。
- 不删除旧缓存和旧表，除非先产出回滚方案。

### E. 产品交互、页面信息架构与视觉一致性

职责：

- 全站页面归类、导航命名、按钮文案、状态表达。
- 复杂页面的信息层级、筛选器、空状态、加载状态。
- 移动/小屏可用性、左右侧栏折叠、表头固定。

主要文件：

- `deploy/frontend/index.html`
- `deploy/frontend/app.html`
- `docs/UX_REFACTOR_PLAN.md`
- `docs/SYSTEM_UPGRADE_REVIEW.md`

边界：

- 不改变后端数据口径。
- 不用视觉文案掩盖数据不一致。

### F. 云端运维、GitHub、发布与验证

职责：

- `make check`、`make deploy`、`make smoke`、`make status`。
- GitHub 分支、PR、合并后部署。
- 云端容器状态、部署记录、回滚建议。
- 低风险检查外包给本地小模型。

主要文件：

- `Makefile`
- `scripts/`
- `docs/AUTOMATION_RUNBOOK.md`
- `docs/GITHUB_AUTOMATION.md`
- `docs/progress.md`

边界：

- 不改业务逻辑。
- 不输出或提交密钥。
- 不在未验收时自动合并多个子对话代码。

## 3. 总控工作流

总控每轮做：

1. 读取 `docs/SUBDIALOG_THREAD_REGISTRY.md` 和最新 `docs/subdialog-handoffs/`。
2. 判断是否有模块冲突。
3. 给子对话派发具体任务，明确写范围、禁止项、验收标准。
4. 收回子对话交付摘要、分支名、提交、验证结果。
5. 选择需要合并的成果，运行 `make check`。
6. 如需上线，执行 `make deploy`、`make smoke`、`make status`。
7. 更新 `docs/progress.md` 和 `docs/SHARED_CONTEXT.md`。

## 4. 子对话交付规则

每个子对话结束必须输出：

- 本轮目标。
- 实际改了什么。
- 文件清单。
- 验证命令和结果。
- 是否部署。
- 风险和未完成事项。
- 给总控的合并建议。

如果有文件变更，优先提交到独立分支；如果不能提交，至少写入 `docs/subdialog-handoffs/YYYY-MM-DD-专项名-主题.md`。

## 5. 锁定规则

开始改之前，子对话应在交付摘要或进度里声明：

- 锁定模块。
- 预计修改文件。
- 是否会碰 `deploy/backend/main.py`。
- 是否会碰 `deploy/frontend/index.html` 和 `deploy/frontend/app.html`。

同一时间只允许一个子对话主改以下高冲突区域：

- `deploy/backend/main.py`
- `deploy/frontend/index.html` / `deploy/frontend/app.html`
- 云端部署
- 本地/云端数据库结构

## 6. 自动化边界

当前环境可用多 agent 临时协作，但未确认能直接创建用户侧持久子对话框。因此：

- 持久子对话：建议用户在 Codex 侧边栏手工创建，并把 Thread ID 或对话名称填入 `docs/SUBDIALOG_THREAD_REGISTRY.md`。
- 临时并行分析：总控可在单轮中使用子 agent 做局部代码阅读或低风险验证。
- 自动回收：优先读取 `docs/subdialog-handoffs/`，不要只依赖聊天记忆。
