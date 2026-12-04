# 在华硕本机接手开发

这份说明用于从旧的“Mac 编辑、华硕 WSL 运行”方式转向华硕本机开发。
源码在 GitHub 的 `dev` 分支；旧环境记录见 [Mac/WSL 开发说明](mac-wsl-development.md)。
旧环境尚未因此文档或 `git pull` 自动切换。

## 获取代码

在华硕 WSL 终端操作。已有本项目的 Git 工作副本时，先检查分支和改动：

```sh
git status
git branch --show-current
git remote -v
```

只有工作区干净、远端是 `roey-cheng/AI-teaching-agent` 且分支为 `dev` 时执行：

```sh
git pull --ff-only origin dev
```

如果存在本地修改，先保留并比较，不用 `reset --hard` 覆盖。
已部署的 `/home/ruyi/projects/AI-teaching-agent-runtime` 原本是同步运行副本，
没有 `.git`；不能直接在这个目录 `pull`。如果尚无合适的 Git 副本，可克隆到新的目录：

```sh
mkdir -p ~/projects
cd ~/projects
git clone --branch dev https://github.com/roey-cheng/AI-teaching-agent.git AI-teaching-agent-dev
```

仓库如要求登录，使用自己的 GitHub 账号。若目标目录已存在，先核实内容，不能删除覆盖。

## 保留现有数据，再切换运行目录

以下来自旧部署记录，切换前需要在华硕现场核实：

- 原运行目录：`/home/ruyi/projects/AI-teaching-agent-runtime`。
- 私有配置：`/home/ruyi/.local/share/ai-teaching-runtime`，不在 Git 中。
- 日常 MySQL Compose 项目：`ai-teaching-wsl-daily-20261123`，端口 `15306`。
- 原前后端：用户级 systemd 服务，回环端口 `5173` / `8000`。

先备份最新数据库并验证备份，再比较新旧代码和课件/索引；原运行目录和数据库卷继续保留。
`.env`、原始课件、解析结果、向量、评测输出与 Codex 对话都不随 Git 拉取。
`tools/course_import/src/course_import/chunk_*.json` 是分块工具依赖的版本化来源修正规则，
与被忽略的本地解析、评测产物不同。

在新目录根据锁文件安装 WSL 原生依赖（后端需 Python 3.14）：

```sh
cd ~/projects/AI-teaching-agent-dev/backend
uv sync --locked
cd ../frontend
npm ci
```

现有 `tools/wsl_dev/run_service.py` 和 systemd 模板仍指向旧运行目录。
切换前核对并更新实际服务路径、工作目录、私有配置与 RAG 路径。
不要在未检查数据库配置时直接运行根目录 Compose；不要运行 `docker compose down -v`。
新服务接管前停止旧前后端，避免两套代码同时写业务数据库。
确认登录、原会话、新消息、课件引用及重启后持久化均正常，再停用 Mac 同步流程。

## Codex 对话

开发对话在单独提供的文字归档里，不提交 GitHub。可让新 Codex 聊天读取归档补充背景。
文字归档不等同于可直接恢复到侧栏的原会话格式。
