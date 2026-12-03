# Mac 编辑、WSL 运行

唯一编辑目录是 Mac 的 `/Users/roey/projects/AI-teaching-agent`，使用 `dev` 分支。
Zed 和 ChatGPT Work 都打开该目录。不要在 WSL 修改运行副本。

## 目录与安全边界

- WSL 运行副本：`/home/ruyi/projects/AI-teaching-agent-runtime`
- WSL 私有配置、同步基线及历史代码归档：`/home/ruyi/.local/share/ai-teaching-runtime`
- 原 WSL 目录 `AI-teaching-agent-mac-20261025` 保留，不覆盖。
- 同步不会复制 `.git`、`.env*`、编辑器配置、数据目录、SQL 备份、数据库卷、`.venv` 或 `node_modules`。
- 同步包含已跟踪和未被 Git 忽略的源文件；遗留的 `FROM`、`LIMIT`、`ORDER` 文件保留在 Mac，不同步。
- 每次同步会检查运行副本是否被单独修改；有冲突就停止，不覆盖。原版本先归档；Mac 删除的源文件在远端移入历史目录，不直接销毁。
- WSL 的依赖由 `uv sync --locked` 和 `npm ci` 在 WSL 安装。不会复制 Mac 的依赖目录。
- 本工具不执行 `git add`、commit、push，也不自动执行数据库迁移。

## 日常命令（在 Mac 项目根目录）

```sh
cd /Users/roey/projects/AI-teaching-agent
python3 tools/wsl_dev/local.py sync
python3 tools/wsl_dev/local.py install   # 修改依赖后执行；使用锁文件
python3 tools/wsl_dev/local.py restart  # 服务配置完成后，应用后端代码变更
python3 tools/wsl_dev/local.py tunnel
```

Mac 网页地址：<http://127.0.0.1:15173>；后端就绪检查：<http://127.0.0.1:18000/ready>。
`restart` 后启动需要几秒钟；等 `/ready` 成功再访问。
SSH 只转发前后端的回环端口，不转发 MySQL，也不开放局域网监听。
Mac 重启、WSL 重启或网络中断后可重新执行 `tunnel`。

```sh
python3 tools/wsl_dev/local.py status
python3 tools/wsl_dev/local.py logs backend
python3 tools/wsl_dev/local.py logs frontend
python3 tools/wsl_dev/local.py test
python3 tools/wsl_dev/local.py test-mysql
```

日志跟随用 `Ctrl+C` 退出。`test` 包括同步安全测试、后端单元测试、前端测试/类型检查/构建；
`test-mysql` 使用专门的临时 MySQL 容器，不使用业务数据卷。需要 WSL Docker 权限。

WSL 服务是用户级 systemd 服务，已设置开机启动和 linger，关闭 SSH 终端不会关闭服务。
Windows/WSL 必须保持运行；Windows 关机、睡眠或网络断开时网页不可用。
Mac 的 `15173` 和 `18000` 只是 SSH 转发，不运行 Node/Python 或数据库。

依赖变化时，先 `stop`，再 `sync`、`install`、`start`，避免更新正在运行的依赖目录。
普通源码修改使用 `sync` 后 `restart`；前端通常也会自动热更新。
数据库 schema 变化需要单独备份、停止后端并运行迁移，本同步工具不会自动迁移。

## 实际运行环境

| 项目 | 状态/位置 |
| --- | --- |
| 唯一编辑目录 | Mac `/Users/roey/projects/AI-teaching-agent`，`dev` |
| 运行副本 | WSL `/home/ruyi/projects/AI-teaching-agent-runtime`，无 `.git`，不在此编辑 |
| 后端/前端 | WSL `127.0.0.1:8000` / `127.0.0.1:5173` |
| 日常数据库 | WSL `127.0.0.1:15306`，Compose 项目 `ai-teaching-wsl-daily-20261123` |
| WSL 私有配置 | `/home/ruyi/.local/share/ai-teaching-runtime/backend-environment.json`，0600 |
| Mac 原前后端 | 已停止；原 `5173` / `8000` 不再由本项目监听 |
| Mac 原 MySQL | 已停止；保留 `ai-teaching-assistant_mysql_data` 卷 |
| WSL 原 3306 / 13306 | 原配置和原卷保留，没有覆盖；日常服务不连接它们 |
| WSL 验收 14306 | 已停止；保留验收卷及备份 |

WSL 配置独立于 Mac `.env`。仅将已验证的 `MODEL_API_KEY` 经 SSH 一次性供应给新私有配置，
没有复制整个 `.env`，没有修改旧 WSL 配置。前后端、MySQL 均仅绑定回环地址。
这是本地开发环境：Turnstile、可信代理强制检查、Secure Cookie 和后台记忆任务关闭。
没有复制 Mac 的 LangSmith 凭据；如需 tracing，单独在 WSL 私有配置中配置。

## 迁移验收记录（2026-11-23）

已完成实际切换，未提交或推送代码。

- 本次审计与备份：`/Users/roey/Documents/Codex/2026-11-21/new-chat/migration-live/20261123T071740Z`
- 原 WSL 代码归档（包含未提交文件和原配置，仅保存在 WSL）：
  `/home/ruyi/.local/share/ai-teaching-migration/20261123T071740Z/old-code-preserved/project-preserved.tar.gz`
- 双方数据库均有新备份。Mac 最终快照与 WSL 13306 逐行一致，WSL 原 3306 无独有业务写入。
- Mac 前后端正常退出后，确认无数据库事务，再设置 `super_read_only=ON`，生成最终备份。
  备份前后行哈希一致，恢复后逐行一致；期间没有遗漏的新写入。
- 最终源数据包含 2 个用户、13 个会话、60 条消息、30 次成功生成；最终恢复从该快照进行。
  验收使用单独测试账号/会话，最终运行库中另保留一组标为 `WSL migration verification — daily` 的验收记录。
- 运行既有 schema 迁移到 0005，并创建原生 checkpoint 表。既有 0004 迁移按主题规则从活动画像中移除了 2 条旧主题；
  完整旧画像仍保存在 Mac 原卷、WSL 13306 和 SQL 备份。其他原业务记录逐行一致。
- 新运行数据库默认 collation 使用 `utf8mb4_0900_ai_ci`，与原生 MySQL checkpointer 的 `JSON_TABLE` 比较一致；
  保留恢复来的业务表 collation，未改 Mac 或 WSL 旧库。
- WSL 当前后端标准测试套件 **574/574 通过**，包括 29 项真实 MySQL/checkpoint/memory 集成测试。
  前端 **21 项测试、类型检查、构建通过**；同步安全 **7 项通过**。
- 网页实际登录、数据库写入/读取、真实 DeepSeek 流式聊天通过；刷新后答案仍可见。
  日常库再次通过端到端接口验收，重启 WSL 服务后登录和历史答案持久化再次通过。
- 已将日常数据库备份恢复到 Mac 独立验证卷，所有表逐行一致，验证容器随后停止。
  这是备份恢复演练，不是把业务切回 Mac。
- 旧 `backend/scripts/check_migration_mysql.py` 仍按旧 0003/旧双 Agent 接口构造用例，执行失败，日志保留。
  未将它算作通过；`test-mysql` 使用当前标准套件和隔离数据库，不会执行该过期脚本。
- Mac 尚有无关的 `welcome-to-docker` 容器（8088）。未获停用确认，因此保留该容器和 Docker Desktop。

主要证据在上述私有迁移目录：`final-source-comparison.json`、`mac-db-final/`、
`acceptance-http-verification.json`、`daily-http-verification.json`、`reopen-http-verification.json`、
`daily-verified-backup/`。远端相同时间戳目录保存部署、旧代码归档和测试日志。
备份包含用户数据，勿提交 Git、分享公开链接或粘贴 SQL/配置到聊天。

## 回退到 Mac（需要时执行，不是日常操作）

不能直接启动 Mac 旧 3306：它是切换前的历史数据，缺少之后的聊天。也不要用 `docker compose down -v`。
下面的私有回退工具会先停止华硕前后端、冻结最新库、备份并下载，然后只恢复到 Mac 的新卷/23306。
旧 Mac 卷和 WSL 卷不会覆盖。若 WSL 无法连接，先恢复连接；不要假装旧快照包含最新数据。

1. 确保 Docker Desktop 已启动。在 Mac 项目根目录生成包含最新写入的回退快照：

```sh
MIGRATION_STAGE=/Users/roey/Documents/Codex/2026-11-21/new-chat/migration-live/20261123T071740Z
python3 "$MIGRATION_STAGE/recovery.py" prepare
```

命令会打印新的 `rollback-...` 备份目录；WSL 此时保持停止/只读。不要另行重启它。

2. 将上一条输出的完整目录作为参数（不要使用旧的初始快照）：

```sh
python3 "$MIGRATION_STAGE/recovery.py" restore /完整路径/rollback-刚才的时间戳
```

只有出现 `All restored rows verified` 才继续。恢复到 Mac 新 MySQL `127.0.0.1:23306`；
使用 Mac 原数据库账号配置，不改 `.env`。恢复工具已对本次日常快照做过真实恢复验证；
未来执行仍会重新校验备份 SHA-256 和全部表行哈希。任何失败都停在原卷保留的状态，不强行继续。

3. 在 Mac 后端终端启动（现在才重新使用 Mac 运行环境）：

```sh
cd /Users/roey/projects/AI-teaching-agent/backend
uv sync --locked
DB_HOST=127.0.0.1 DB_PORT=23306 uv run --no-sync python -m app.db.migrate
DB_HOST=127.0.0.1 DB_PORT=23306 HTTP_COOKIE_SECURE=false HTTP_REQUIRE_TRUSTED_PROXY=false TURNSTILE_ENABLED=false MEMORY_BACKGROUND_ENABLED=false HTTP_ALLOWED_ORIGINS='["http://127.0.0.1:5173","http://localhost:5173"]' uv run --no-sync uvicorn app.main:app --host 127.0.0.1 --port 8000
```

4. 另一个 Mac 终端启动前端：

```sh
cd /Users/roey/projects/AI-teaching-agent/frontend
npm ci
npm run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

检查 `http://127.0.0.1:8000/ready`，再在 `http://127.0.0.1:5173` 验证登录、原会话和一次聊天。
通过后才把入口改为 5173；保持 WSL 停止/只读，避免两边各自写入。
前后端用各自终端的 `Ctrl+C` 停止，数据库用恢复工具打印目录里的 Compose 配置停止；不要删卷。

回退后若 Mac 已产生新写入，再切回 WSL也必须重新冻结、备份和比较；不可简单解锁 WSL 旧快照。
若在回退准备/恢复过程中报错，保留打印的状态目录与所有卷，先检查错误再继续，不重复覆盖旧目录。
