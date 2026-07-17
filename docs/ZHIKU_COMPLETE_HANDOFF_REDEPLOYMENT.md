# 智库控制台完整交接与重部署手册

版本：v1.0
更新日期：2026-06-16
适用项目：智库设备看板 / 智库控制台 / Zhiku Dashboard
仓库地址：`git@github.com:gaogoying-sudo/zhiku.git`

这份文档用于把当前智库控制台项目交给新的 Codex、其他 AI Agent 或同事继续开发。目标是：新环境可以在不依赖历史聊天记录的情况下，理解项目能力、恢复部署、补齐运行数据、继续开发，并避免污染生产数据和云端环境。

## 0. 给新 Codex 的一段话

如果你是在新对话框接手本项目，请先完整阅读这段：

```text
你正在接手“智库控制台”项目。请先读取：
1. docs/ZHIKU_COMPLETE_HANDOFF_REDEPLOYMENT.md
2. docs/SHARED_CONTEXT.md
3. docs/progress.md
4. docs/AI_COLLABORATION_PROTOCOL.md
5. docs/AUTOMATION_RUNBOOK.md

接手后第一步只做环境确认：
- git status --short
- git branch --show-current
- git log -1 --oneline
- make check

不要直接改生产数据库。
不要提交 .env、config/db_config.env、deploy/db_data、deploy/api_cache、output、源 Excel、日志包、导出文件。
不要全表扫描 btyc.sop_machinelog。
不要把候选风险写成事故结论。
不要让子对话框直接部署云端，云端部署由主控对话框统一验收后执行。

前端如果改 deploy/frontend/index.html，必须同步 deploy/frontend/app.html。
部署前必须 make check。
部署后必须 make smoke 和 make status。
所有云端部署、数据导入、结构化任务、GitHub 分支合并，都要记录到 docs/progress.md；影响后续理解的事实还要同步到 docs/SHARED_CONTEXT.md。
```

## 1. 当前项目身份

项目名称：智库设备看板 / 智库控制台
主要用途：围绕单台设备、菜谱、生产日志、功率、温度、风险规则和售后诊断，做查询、结构化、导出和安全分析。
当前线上地址：`http://82.156.187.35:8085`
云端部署目录：`/opt/zhiku-dashboard`
本地当前项目目录：`/Users/kaf/Projects/codex project/zhiku-agent`
当前 GitHub 仓库：`git@github.com:gaogoying-sudo/zhiku.git`

创建本文件时的本地状态：

```text
分支：codex/thermal-chart-action-timeline
最近提交：c002f7c feat: add recipe safety cleaning workflow
状态：存在未提交改动和新增协作文档/脚本，接手者必须先 git status 检查，不要盲目覆盖。
```

## 2. 技术栈与部署形态

后端：

- FastAPI
- Python
- MySQL 8.0 作为本地结构化库
- 公司只读源库作为数据来源
- 本地磁盘缓存 `/app/cache`

前端：

- 单文件 Vue 页面
- Bootstrap 风格
- Nginx 静态托管
- 主要文件：
  - `deploy/frontend/index.html`
  - `deploy/frontend/app.html`

容器：

- `zhiku-web`：Nginx，公网入口，默认端口 `8085:80`
- `zhiku-api`：FastAPI，默认端口 `8086:8000`
- `zhiku-mysql`：本地 MySQL，默认端口 `3308:3306`

云端推荐只开放：

- `8085`：网页访问
- `22`：SSH 运维

`8086` 和 `3308` 原则上不要对公网开放，除非临时排障且有安全组限制。

## 3. 敏感信息与禁止提交清单

以下内容不能提交 GitHub，也不要贴到普通对话里：

- `deploy/.env`
- `config/db_config.env`
- 数据库密码、服务器 SSH 密码、登录账号密码
- `handover/01-SECRETS-AND-ACCOUNTS.md`
- `deploy/db_data/`
- `deploy/api_cache/`
- `output/`
- 公司源 Excel
- 原始日志包、解压日志、导出结果

仓库里只允许保留：

- `.env.example`
- 代码
- 非敏感文档
- 小型样例数据
- 可复现脚本

新服务器部署时，账号密码重新生成即可。登录账号用环境变量：

```text
ZHIKU_USERS=admin:新密码:admin,user01:新密码:user
AUTH_SECRET=新的随机长字符串
SESSION_TTL_SECONDS=604800
```

更换 `AUTH_SECRET` 会让旧登录态全部失效，这是正常现象。

## 4. 最小重部署所需材料

如果只是让系统在新云服务器上跑起来，至少需要：

1. GitHub 代码仓库
2. `deploy/.env`，由 `.env.example` 复制并填入
3. Docker / Docker Compose
4. 公司只读库访问配置
5. 可访问公网的 `8085` 端口

基础命令：

```bash
git clone git@github.com:gaogoying-sudo/zhiku.git
cd zhiku
cp deploy/.env.example deploy/.env
# 编辑 deploy/.env，填入新 MySQL root 密码、AUTH_SECRET、登录用户、只读库配置
cd deploy
docker compose up -d --build
docker compose ps
```

如果要完整保留当前云端已经解析/入库/缓存的数据，还需要迁移：

1. 本地 MySQL 数据库 `zhiku_db`
2. `/opt/zhiku-dashboard/api_cache`
3. `/opt/zhiku-dashboard/data`
4. 已导入的菜谱安全清洗批次数据
5. 已解析的日志生命周期结构化表

推荐迁移方式是 `mysqldump`，不建议直接热拷贝 `deploy/db_data`。只有在 MySQL 已停止且版本一致时，才考虑拷贝整个 `db_data`。

## 5. `.env` 关键配置

参考 `deploy/.env.example`，新环境至少需要这些变量：

```text
MYSQL_ROOT_PASS=新本地MySQL密码
ADMIN_TOKEN=新管理Token

SOURCE_DB_HOST=公司只读库地址
SOURCE_DB_PORT=公司只读库端口
SOURCE_DB_USER=公司只读库用户名
SOURCE_DB_PASS=公司只读库密码

MAX_DEVICE_LOGS=5000
INLINE_LOG_LIMIT=1000
CACHE_TTL_SECONDS=300
CACHE_DIR=/app/cache

AUTH_SECRET=新随机会话密钥
SESSION_TTL_SECONDS=604800
ZHIKU_USERS=admin:新密码:admin,user01:新密码:user
```

只读源库账号只允许读，不允许写。所有结构化沉淀写入本地 `zhiku_db`。

## 6. 标准开发与部署流程

每次开发前：

```bash
git status --short
git branch --show-current
git log -1 --oneline
```

每次前端改动必须保持两个文件同步：

```text
deploy/frontend/index.html
deploy/frontend/app.html
```

优先使用：

```bash
make check
make deploy
make smoke SMOKE_KEYWORD=作业热安全分析 SMOKE_SN=0105222506020185
make status
```

常用冒烟关键词：

```text
设备档案
日志生命周期
作业列表
作业热安全分析
温度诊断
功率诊断
菜谱安全清洗
热物性库
```

部署完成后必须回报：

- 分支名
- commit SHA
- 部署时间
- 修改文件
- 验证命令和结果
- 是否需要强刷浏览器缓存
- 已知风险

## 7. 已交付功能总清单

### 7.1 登录与用户

- 固定账号登录
- 基于 `ZHIKU_USERS` 的轻量账号体系
- `admin` / `user` 角色
- 资料弹窗和用户归属标记
- API 登录校验
- 本地浏览器缓存历史设备
- 会话过期控制

### 7.2 设备档案

- 单设备 SN 查询
- 设备基础档案
- 客户/地区/版本展示
- 最近在线时间
- 硬件版本、上位机版本、ROM 版本、App 版本等字段
- 历史设备列表
- 本地缓存切换
- 客户名、地域、设备号模糊查找设备

### 7.3 版本治理

- 单设备软件版本展示
- 全局设备版本分布
- 不同版本归类
- 设备版本升级时间
- 用于排查“同事给的上位机版本与系统显示版本不一致”的问题

### 7.4 生产记录

- 单设备生产记录
- 月度生产总结
- 每月生产次数、菜谱数、首次/末次生产、累计耗时、平均耗时
- 点击月度记录展开/收起当月生产明细
- 总菜谱数量可进入关联菜谱数据
- 生产间隔分析
- 长间隔、异常耗时、短时异常候选
- 支持按菜谱/资源/分类/状态筛选

### 7.5 菜谱与资源

- 菜谱归档
- 菜谱分类汇总
- 菜谱步骤明细
- 资源标签识别：
  - 加热/功率
  - 搅拌
  - 锅位
  - 自动投料
  - 人工投料
  - 油路/油桶
  - 猪油桶/猪油
  - 润锅
  - 洗锅
  - 水淀粉
- 资源多选筛选，按交集过滤
- 猪油、水淀粉、油桶注油等从“分类”中剥离为资源标签
- 每个菜谱可查看设备资源覆盖
- Excel 多 Sheet 导出

### 7.6 菜谱资源检索

- 跨设备、客户、时间范围的菜谱检索
- 支持客户角度、设备号角度、当日使用机器角度
- 服务端缓存和浏览器缓存
- 检索结果导出
- 明细样本、客户汇总、设备汇总、菜谱汇总

### 7.7 菜谱 Top 榜

- 按时间范围生成菜谱烹饪 Top 榜
- 支持 Top 50 / 100 / 200 / 500 / 1000
- 支持按烹饪次数、覆盖设备数、覆盖客户数、累计时长排序
- 汇总液料、水、油、调料、全部配料、机器执行步骤
- 异步任务
- 参数哈希去重
- 缓存命中复用
- Excel 多 Sheet 导出

### 7.8 日志包下载

- 从 `machine_ftp` 读取设备日志包记录
- 展示日志 zip 文件、大小、上传时间、COS 下载状态
- 按日期过滤
- 单包下载
- 下载链接通过 COS 重定向，避免应用服务器承载大文件流量

### 7.9 日志生命周期中心

- 单设备日志生命周期管理
- 五阶段状态：
  - 远端可见
  - 已下载
  - 已解压
  - 已解析
  - 已入库
- 支持失败状态保留，不丢失本地阶段状态
- 支持后台补齐任务入口
- 支持批量选择日志包
- 支持日志包补齐解析
- 支持重试、清缓存、查看血缘
- 已下载 / 已解压 / 已解析 / 已入库 / 失败状态不能被远端刷新覆盖

### 7.10 日志包诊断

- 日志包体检接口
- ZIP 下载/解压诊断
- 关键日志文件识别
- 日志内部时间范围识别
- 日志内部作业片段重建
- 数据库生产记录匹配
- DB 未匹配时降级展示日志内证据
- 支持识别：
  - 烹饪开始
  - 快速养锅
  - 功率设置
  - 温度三元组
  - 投液料
  - 倾锅 / 转锅
  - DataCollectManager
  - CNEngine speak
  - updateRobotScene

### 7.11 日志数据对账

- 针对单个 `file_id` 做日志对账
- 对账层级：
  - 原始日志包
  - 解压文件
  - log_semantics 解析产物
  - integration_payload
  - 本地 MySQL 结构化表
  - 生命周期页面
  - 作业列表
  - 热安全分析
  - 导出结果
- 输出 JSON / Markdown 对账报告
- 检查 parser_version、source_file_id、session_id、recipe_id、时间范围、温度、功率、事件数量等字段

### 7.12 温度诊断

- 单设备作业温度解析
- 单包/多包日志分析
- 锅体温度曲线
- 多道菜识别
- 相对秒排序
- 最高温定位
- 温度源与主控动作对齐
- 温度采样、android 日志、temperature 日志合并展示
- 支持点击步骤定位附近温度日志
- 支持温度阈值筛选

### 7.13 温度校正

- 单独的温度校正筛选能力
- 关键字包含“完成温度矫正”等同类语义
- 可按设备、日期范围查找校正行为
- 面向所有设备，不是单台设备专用

### 7.14 功率诊断

- 单次烹饪功率曲线
- 指令功率与实际输出功率拆列
- 功率单位从 W 转 kW
- 能量按持续时间积分：
  - `E = Σ(P × Δt)`
- 支持 kWh、kWs、kJ 等单位切换
- 支持按人工选择菜谱过滤
- 显示当前实际能量、指令能量、跟随率
- 展示日志包内烹饪作业表
- 展示步骤功率与能量表

### 7.15 作业列表

- 从结构化库读取作业
- 支持日期范围、菜谱关键词、最高温度阈值、风险标签筛选
- 支持补齐最近日志
- 支持进入热安全分析
- 支持查看日志证据
- 支持导出当前筛选 CSV：
  - 接口：`GET /api/device-jobs/{sn}/export.csv`
  - 支持当前筛选条件
  - 默认最多 5000 条，后端硬上限 10000 条

### 7.16 作业热安全分析

- 单次作业热安全工作区
- 温度、指令功率、实际功率同屏
- 左 Y 轴温度，右 Y 轴功率
- 固定建议量程：
  - 温度 0-400°C
  - 功率 0-20kW
- 支持大图模式/紧凑模式
- 支持动作节点、动作轨道、关键动作卡片
- 支持点击最高温卡片定位到原始日志行
- 支持点击动作节点定位证据表
- 支持 android 日志和 temperature 日志同时间段原始窗口
- 支持把同秒内容合并展示
- 温度字段口径：
  - android 三元组：机芯温度 / 线盘温度 / 锅体测温
  - temperature 三元组：计算温度 / 红外实测温度 / 屏幕显示温度
  - K 比值仅针对 temperature：红外实测温度 ÷ 计算温度，保留两位小数

### 7.17 热过程分析

- 单菜热过程工作台
- 理论能量、实际功率、投料、温度预测基础展示
- 支持能量单位选择：
  - kJ
  - kWh
  - kWs
- 用于后续锅体真实温度预测模型建设

### 7.18 热物性库

- 食材热物性知识库
- 食材分类
- 比热容
- 升温能量估算
- 水分/油脂字段
- 烟点/沸点/闪点/自燃点参考
- 风险分类
- 数据来自源库食材、菜谱配料、人工种子库和规则归类
- 第一版是工程底座，不作为最终安全阈值

### 7.19 菜谱安全清洗

- 从源 Excel 导入菜谱原始数据
- 本地结构化入库
- 当前源数据样例：
  - 文件：`/Users/kaf/Documents/菜谱原始数据-纯净版.xlsx`
  - Sheet：`菜谱原始过程`
  - 菜谱：27968
  - 步骤：433026
  - 配料：344038
- 本地表：
  - `recipe_import_batches`
  - `recipe_safety_base`
  - `recipe_safety_steps`
  - `recipe_safety_ingredients`
  - `recipe_safety_rules`
  - `recipe_safety_hits`
  - `recipe_safety_summary`
  - `recipe_safety_usage_cache`
  - `recipe_safety_usage_index`
  - `recipe_safety_usage_prewarm_tasks`
  - `recipe_safety_usage_prewarm_items`
- 当前核心四条风险规则：
  - `R011`：润锅结束后 80% 至满功率运行 5 秒以上未投油
  - `R012`：投油结束后 80% 至满功率运行 5 秒以上未投放任何食材
  - `R013`：全程 10kW 以上烹饪
  - `R014`：烹饪温度 300°C 以上占比超过总时间 50%
- 注意：`R014` 目前依赖菜谱温度曲线数据，历史 Excel 中可能为空，所以命中可能为 0。
- 命中结果是候选风险，不是事故结论。

### 7.20 菜谱安全详情关联

- 菜谱安全清洗详情弹窗
- 展示规则命中、菜谱步骤、配料
- 关联生产日志索引
- 关联设备 Top
- 关联客户 Top
- 最近生产记录
- 可跳转到设备/作业/热安全分析
- 若关联生产日志为 0，可能是使用缓存未预热、源库查询超时、或该菜谱未出现在当前时间范围结构化库中。

### 7.21 全局安全总览

- 安全总览页面
- 告警明细页面
- 全局风险分布
- 高危设备和菜谱排行
- 趋势入口
- 当前依赖结构化作业库和规则扫描结果，结构化数据不足时页面可能为空。

### 7.22 系统审计与缓存

- 登录与查询基础审计
- 缓存清理入口：
  - 设备缓存
  - 菜谱检索缓存
  - 本地浏览器缓存
- 服务端共享缓存
- 磁盘缓存
- 浏览器本地缓存
- 结构化库缓存

### 7.23 多对话框协作

- 已新增多子对话框协作规范
- 主控对话框职责：
  - 拆任务
  - 收摘要
  - 判断冲突
  - 合并代码
  - 统一部署
  - 统一验收
- 子对话框原则：
  - 不直接部署
  - 不直接改生产数据库
  - 不大改全局文档
  - 只提交小范围 handoff
- 相关文档：
  - `docs/MULTI_DIALOG_COLLABORATION.md`
  - `docs/SUBDIALOG_TEMPLATES.md`
  - `docs/SUBDIALOG_THREAD_REGISTRY.md`
  - `docs/subdialog-handoffs/`

## 8. 关键后端模块与接口

主后端文件：

```text
deploy/backend/main.py
```

重要模块：

```text
deploy/backend/log_semantics/
deploy/backend/recipe_safety.py
```

重要接口示例：

```text
POST /api/login
GET  /api/me
GET  /api/search/{sn}
GET  /api/search/{sn}/month/{month}
GET  /api/devices/search
GET  /api/device-versions

GET  /api/device-jobs/{sn}
GET  /api/device-jobs/{sn}/export.csv

GET  /api/devices/{sn}/log-lifecycle
POST /api/devices/{sn}/log-backfill
GET  /api/log-packages/{file_id}/lineage
GET  /api/log-package-diagnostics/{file_id}

GET  /api/cook-temperature/{sn}
GET  /api/cook-temperature-structured/{sn}
GET  /api/thermal-safety-workspace/{sn}

GET  /api/recipe-safety/batches
GET  /api/recipe-safety/summary
POST /api/recipe-safety/import
GET  /api/recipe-safety/export
GET  /api/recipe-safety/recipes/{recipe_id}
GET  /api/recipe-safety/recipes/{recipe_id}/usage

GET  /api/thermal-knowledge
POST /api/thermal-knowledge/sync

GET  /api/safety/overview
GET  /api/safety/alerts
POST /api/safety/scan
```

## 9. 本地结构化数据库表

本地 MySQL 数据库：`zhiku_db`

主要表：

```text
watched_devices
device_log_packages
log_parse_tasks
log_parse_task_items

cook_jobs
cook_temperature_samples
cook_action_events
cook_power_events

recipe_usage_daily_local
device_log_event_scans
device_log_events

ingredient_thermal_properties
ingredient_thermal_sync_runs

safety_scan_runs
safety_scan_alerts
safety_daily_stats

recipe_import_batches
recipe_safety_base
recipe_safety_steps
recipe_safety_ingredients
recipe_safety_rules
recipe_safety_hits
recipe_safety_summary

recipe_safety_usage_cache
recipe_safety_usage_index
recipe_safety_usage_prewarm_tasks
recipe_safety_usage_prewarm_items
```

这些表会由后端启动或相关接口初始化。不要手工删除生产库表。

## 10. 数据重建与补齐流程

### 10.1 只让系统跑起来

只需要代码、`.env`、Docker Compose。

### 10.2 恢复热物性库

以管理员登录后调用：

```text
POST /api/thermal-knowledge/sync?recipe_limit=20000
```

如果数据量大，建议改为脚本或后台任务，不要长时间阻塞 HTTP。

### 10.3 恢复菜谱安全清洗库

需要把源 Excel 放到服务器可读路径，例如：

```text
/app/cache/菜谱原始数据-纯净版.xlsx
```

然后管理员调用：

```text
POST /api/recipe-safety/import
```

请求体示例：

```json
{
  "file_path": "/app/cache/菜谱原始数据-纯净版.xlsx",
  "batch_name": "recipe_safety_YYYYMMDD",
  "output_path": "/app/cache/recipe_safety_cleaned_YYYYMMDD.xlsx",
  "dry_run": false,
  "force": true
}
```

导入后检查：

```text
GET /api/recipe-safety/batches
GET /api/recipe-safety/summary
```

### 10.4 恢复设备日志结构化库

对重点设备：

```text
POST /api/structured/watch/{sn}
POST /api/devices/{sn}/log-backfill
GET  /api/devices/{sn}/log-lifecycle
```

不要一次性拉全量设备。原则是：用户关注某台设备，先把这台设备纳入关注，再逐步补齐日志。

### 10.5 恢复菜谱生产关联索引

菜谱安全详情中的“关联设备/客户/最近生产记录”依赖 usage cache/index。
如果新环境为空，需要重新预热：

```text
POST /api/recipe-safety/usage-cache/prewarm
GET  /api/recipe-safety/usage-cache/prewarm/{task_id}
GET  /api/recipe-safety/usage-cache/stats
```

## 11. 迁移到新服务器的两种方案

### 11.1 轻量方案：重建数据

适用于新团队试用、开发环境、非完整迁移：

1. 拉代码
2. 填 `.env`
3. `docker compose up -d --build`
4. 登录
5. 调用热物性同步
6. 导入菜谱安全 Excel
7. 对重点设备重新跑日志生命周期补齐

优点：干净、风险低。
缺点：历史结构化日志和缓存要重新生成。

### 11.2 完整方案：迁移本地结构化库

适用于生产环境平移：

旧服务器导出：

```bash
docker exec zhiku-mysql mysqldump -uroot -p zhiku_db > zhiku_db_backup.sql
tar -czf zhiku_runtime_cache.tgz /opt/zhiku-dashboard/api_cache /opt/zhiku-dashboard/data
```

新服务器恢复：

```bash
cd /opt/zhiku-dashboard/deploy
docker compose up -d --build
docker exec -i zhiku-mysql mysql -uroot -p zhiku_db < zhiku_db_backup.sql
tar -xzf zhiku_runtime_cache.tgz -C /
docker compose restart
```

实际命令中的密码和路径由运维按环境处理，不要把密码写进仓库。

## 12. GitHub 工作流

仓库：

```text
git@github.com:gaogoying-sudo/zhiku.git
```

建议分支命名：

```text
codex/功能名
fix/问题名
feature/功能名
```

提交前：

```bash
git status --short
make check
```

推送：

```bash
git push origin 当前分支名
```

PR 描述至少包含：

```text
本轮目标：
修改文件：
新增功能：
数据/表结构影响：
验证命令：
云端是否已部署：
已知风险：
下一轮建议：
```

如果某轮只做云端部署，也要记录部署时间和线上 commit SHA。

## 13. 常见风险与排障经验

### 13.1 页面白屏

常见原因：

- 前端 inline JS 语法错误
- `index.html` 和 `app.html` 不一致
- 浏览器缓存旧 JS
- Vue 模板变量写成了未渲染文本

处理：

```bash
make check
make deploy
make smoke SMOKE_KEYWORD=设备档案 SMOKE_SN=0105222506020185
```

浏览器端强刷：`Cmd+Shift+R`。

### 13.2 日志包显示未生产

不能把“DB 没匹配到生产记录”直接等同于“未生产”。
必须区分：

- 已匹配生产记录
- DB 未匹配，但日志内有作业
- DB 未匹配，仅有养锅/手动动作
- DB 未匹配，日志内无有效作业
- 日志不可下载
- 日志不可解压
- 关键日志缺失
- 时间范围无法识别
- 解析失败

排查用：

```text
GET /api/log-package-diagnostics/{file_id}
GET /api/log-packages/{file_id}/lineage
```

### 13.3 作业热安全分析数据看起来不对

先确认数据来源：

- 结构化库
- 日志补齐
- 浏览器缓存
- 服务端缓存
- 实时解析

温度口径不能混：

- android 三元组：机芯 / 线盘 / 锅体测温
- temperature 三元组：计算 / 红外实测 / 屏显
- K 比值只算 temperature 的红外实测 ÷ 计算

### 13.4 菜谱安全详情关联设备/客户为 0

可能原因：

- usage cache 未预热
- 源库查询超时
- 当前时间范围没有对应生产
- 结构化库里没有该 recipe_id 的作业
- recipe_id/name 映射口径不一致

优先检查：

```text
GET /api/recipe-safety/usage-cache/stats
POST /api/recipe-safety/usage-cache/prewarm
GET /api/recipe-safety/recipes/{recipe_id}/usage
```

### 13.5 查询慢

原则：

- 重复查询走本地结构化库
- 大查询走异步任务
- 同参数走缓存
- 不要每次直接扫源库大表
- 不要扩大 `sop_machinelog` 查询范围

## 14. 子对话框协作方式

当前已经开始把项目拆成多个子对话框。推荐分工：

1. 云端运维、GitHub、发布与验证
2. 日志生命周期与结构化入库
3. 产品交互与页面体验
4. 数据底座、缓存、预聚合与导出
5. 菜谱资源、菜谱安全清洗与热物性库
6. 作业温度、功率与热安全证据

主控对话框必须做：

- 分派任务
- 收取 handoff
- 判断是否冲突
- 合并代码
- 跑 `make check`
- 部署云端
- 线上验收
- 更新 `docs/progress.md`

子对话框不得默认做：

- 直接部署生产
- 直接改生产数据库
- 大范围重构
- 提交 `.env` 或敏感文件

## 15. 下一阶段推荐建设

优先级从高到低：

1. 新服务器一键初始化脚本
2. 数据迁移脚本：dump/restore `zhiku_db` + cache/data
3. 结构化库健康检查页面
4. 菜谱安全 usage cache 稳定预热任务
5. 作业热安全图表继续优化：动作卡片左右排布、重叠控制、坐标轴交互
6. 日志生命周期失败原因统一治理
7. 安全总览页面从空态变为“数据覆盖率 + 缺口提示”
8. 导出审计台账
9. 子对话框自动收集 handoff 并生成主控合并报告
10. 把超长 `deploy/backend/main.py` 逐步拆成 routers / parsers / workers / services

## 16. 新 Codex 第一小时操作清单

接手后按这个顺序做：

```bash
pwd
git status --short
git branch --show-current
git log -1 --oneline
python3 /Users/kaf/.codex/skills/zhiku-project-accelerator/scripts/zhiku_context_digest.py .
sed -n '1,220p' docs/SHARED_CONTEXT.md
sed -n '1,220p' docs/progress.md
make check
```

如果用户要求部署：

```bash
make deploy
make smoke SMOKE_KEYWORD=设备档案 SMOKE_SN=0105222506020185
make smoke SMOKE_KEYWORD=作业热安全分析 SMOKE_SN=0105222506020185
make status
```

如果用户要求 GitHub：

```bash
git status --short
git diff --stat
make check
git add <明确文件>
git commit -m "清晰提交信息"
git push origin <branch>
```

不要在未确认 dirty diff 的情况下整仓 `git add .`。

## 17. 结论

当前智库控制台已经不是单页查询工具，而是一套围绕设备、菜谱、日志、温度、功率、热安全和菜谱安全治理的内部工程平台。

它可以在新云服务器重新部署，但要区分：

- 代码能力：GitHub 拉取即可恢复
- 账号能力：新环境重新生成即可
- 查询能力：需要公司只读库配置
- 历史结构化能力：需要迁移本地 MySQL 或重新跑日志生命周期
- 菜谱安全能力：需要重新导入源 Excel 或迁移本地 `recipe_safety_*` 表
- 热物性能力：需要重新同步或迁移 `ingredient_thermal_properties`

最关键的交接原则：

```text
代码可以重部署，数据底座必须明确来源；
缓存可以重建，结构化库必须可对账；
候选风险不能写成事故结论；
子对话框可以加速，但主控必须统一验收和部署。
```
