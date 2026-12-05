# 课件 RAG 运行链路

后端启动时校验当前课件快照。用户提出课件问题后，现有教学 Agent 调用
`retrieve_course_context`，将当前问题通过 OpenRouter 的 `openai/text-embedding-3-large`
转换为 3072 维向量，在 Milvus 或本地 NumPy 矩阵上做余弦相似度搜索，取前 20 个子块。
工具把问题和候选子块正文一次发给 OpenRouter 的 `mongodb/rerank-3-lite`（Voyage），按返回的顺序回取最多
4 个不同父块。只有零个或一个候选时跳过重排；重排请求超时、失败或返回无效顺序时使用原检索顺序。
工具正文、引用和元数据合计不超过 6000 个固定词表 token；放不下的父块
整体省略，不截断代码或表格。每轮最多检索两次。

Agent 根据返回的正文作答，显示 `[课件文件名, p. 页码]` 引用。页码可点击：
PDF 在新标签页定位到原文件对应页，多页引用分别链接。PPTX 显示页码和原文件入口，暂不内嵌预览。
只读接口 `/api/v1/course-sources/view` 与 `/file` 需要登录；只允许索引中的来源/页码，
并核对 WSL `data/course_materials` 原文件 SHA-256，缺失或版本变化时拒绝展示。材料不支持问题或调用失败时，提示词要求明确说明证据不足，不能伪造页码。
提示词不能保证所有未来回答正确，验收报告必须区分检索命中、引用匹配与答案内容判断。
原有聊天历史、checkpointer、画像记忆、流式输出和登录权限继续使用既有流程。

## 当前数据边界

- 已生成 embedding 的严格可用集合：1612 个子块、605 个父块。
- 这些父块实际引用 26 份文件的 551 个不同来源页，含 36 个跨页父块；这与批次的总覆盖范围不同。
- 模型与维度固定为 `openai/text-embedding-3-large` / 3072；不混用其他模型向量。
- 来源批次包含 27 份课件、652 页，但仍存在隔离内容；**索引不是全部页内容的完整知识库**。
- 原始课件、解析结果、父子块与 gzip 向量都保留。构建运行索引只转换文件，不调用模型。
- 启动核验文件哈希、快照、可用 ID 集合、父子映射、维度、有限数值和归一化；失败则拒绝启用。
- 新建索引先在临时目录校验，再原子替换成新目录；不会覆盖已有不同版本索引。
- 新课件或分块变化时需要生成新快照并仅补对应 embedding；不能手工改行号或替换向量文件。

## 位置

以下路径均相对项目根目录；WSL 根目录为
`/home/ruyi/projects/AI-teaching-agent-runtime`，Mac 唯一编辑目录为
`/Users/roey/projects/AI-teaching-agent`。

| 内容 | 路径 |
| --- | --- |
| 原向量 | `data/course_imports/embeddings-openai-large-ready-20261124/` |
| 严格可用父子正文 | `data/course_imports/embedding-inputs-ready-20261124/` |
| 运行索引 | `data/course_imports/rag-index-openai-large-20261124/` |
| 验收结果 | `data/course_imports/rag-acceptance-20261124/` |
| 索引构建/搜索/父块回取 | `backend/app/rag/index.py` |
| Milvus 导入、核验和检索 | `backend/app/rag/milvus.py` |
| 问题向量化和 Agent 工具 | `backend/app/rag/service.py` |
| 生命周期和 Agent 注入 | `backend/app/main.py`、`backend/app/agent/factory.py` |
| 每轮工具权限和次数限制 | `backend/app/agent/orchestrator.py` |
| 验收脚本 | `backend/scripts/check_course_rag.py` |

## 运行与验证

### WSL 本地 Milvus

在 WSL 的项目根目录执行以下命令。独立 Compose 项目将服务绑定到回环地址，
用 Docker 命名卷保存数据。导入器直接使用已归一化的 `vectors.npy` 和子块 ID，
核对写入的向量和父块映射后发布与快照对应的集合。父块正文、页码及引用仍由 `RAG_INDEX_PATH` 提供。

```sh
docker compose -f compose.milvus.yaml up -d --wait
export PYTHONPATH=backend:tools/course_import/src
export RAG_INDEX_PATH="$PWD/data/course_imports/rag-index-openai-large-20261124"
export RAG_MILVUS_URI=http://127.0.0.1:19530
backend/.venv/bin/python -m app.rag.milvus --index "$RAG_INDEX_PATH" --uri "$RAG_MILVUS_URI"
backend/.venv/bin/python -m scripts.compare_course_rag_milvus --index "$RAG_INDEX_PATH" --uri "$RAG_MILVUS_URI"
```

回归命令使用 30 个缓存问题向量，在重排前逐题比较有序的前 20 个子块、回取父块和页码引用。
输出包含两套检索器的命中题数及存在差异的题号，发现差异时退出码为 1。
2026-12-04 在本地 Milvus 2.6.9 上验证了 1,612 条 3,072 维向量。重复导入复用了已发布的集合。
在上述 30 题中，两套检索器的子块顺序、父块和引用逐题一致。前 20 个子块命中标注答案 30/30，回取标注父块 29/30。
新课件快照应先完成导入和验证，再让后端指向新快照。管理员需按课程 ID 绑定每份原文件及其 SHA-256 版本，命令见 [首位教师与课程课件](../README.md#首位教师与课程课件)。检索在选取前 20 个候选之前限定可见课件，引用预览和下载在每次请求时核对同一份授权。

启动 FastAPI 的进程需同时收到 `RAG_INDEX_PATH`、`RAG_MILVUS_URI` 和原有的查询向量凭据。
启用认证的 Milvus 可通过 `RAG_MILVUS_TOKEN` 提供凭据。
本机 WSL 的 `ai-teaching-backend.service` 从
`~/.config/systemd/user/ai-teaching-backend.service.d/95-rag-milvus.conf` 读取 Milvus 地址。
回退到 NumPy 时，移除该配置文件，保留本地向量文件，然后依次执行 `systemctl --user daemon-reload`
和 `systemctl --user restart ai-teaching-backend.service`。

### 构建索引与 NumPy 验证

代码在 Mac 编辑，通过 `tools/wsl_dev/local.py sync` 同步。所有以下 Python 命令在 WSL 执行。
依赖使用 `backend/uv.lock`；不加载 embedding 模型权重，不需要 GPU 或向量数据库。

```sh
cd /home/ruyi/projects/AI-teaching-agent-runtime
PYTHONPATH=backend:tools/course_import/src backend/.venv/bin/python -m app.rag.index \
  --embeddings data/course_imports/embeddings-openai-large-ready-20261124 \
  --inputs data/course_imports/embedding-inputs-ready-20261124 \
  --output data/course_imports/rag-index-openai-large-20261124
PYTHONPATH=backend:tools/course_import/src backend/.venv/bin/python backend/scripts/check_course_rag.py
```

验收脚本默认只复用 30 个已缓存问题向量，在完整可用索引上计算重排前的召回；不调用 API。
`--live` 才执行真实 Agent 验收，使用内存 checkpoint，不访问业务数据库，保存答案与调用账本。
它设累计 API 上限 $0.50，计入此前 $0.02181732；每次调用前预留费用，完成记录复用，无自动重试。
诊断失败后可用 `--retry-failed` 重试一次；质量修复后可用 `--recheck M11 ...` 复测已答题。
两种方式都限制同一道题最多两次尝试，原答案和失败记录保留，不通过覆盖结果掩盖失败。
费用预留先落盘；进程中断后，尚未取得 usage 的请求仍按预留额占用预算。
连续追问恢复时复用已保存的完整消息协议，不重新付费生成上一轮；已有失败记录需要先诊断。
OpenRouter 按响应的 cost 记账；DeepSeek 按响应 usage 和已核对官方价格计费估算，不能称为发票实付。
不要把测试问题的答案标签送入模型；也不能把这些非随机问题的结果视作全课程准确率。

WSL 启动器发现运行索引后，设置 `RAG_INDEX_PATH`，并从权限 0600 的
`/home/ruyi/.local/share/ai-teaching-runtime/openrouter.env` 读取 `OPENROUTER_API_KEY`。
不把密钥同步回 Mac。通用启动环境需要把 `tools/course_import/src` 加入 `PYTHONPATH`，
并设置相同的索引路径和凭据。未设置索引路径时保持原有聊天能力。

每次检索将问题发给 OpenRouter 获取向量，有多个候选时还会通过 OpenRouter 将问题和候选子块正文发送给 Voyage 重排。
Milvus 模式将查询向量发送给配置的 Milvus 服务，选中的课件父块作为上下文
发送给现有 DeepSeek 聊天模型。课件正文是工具数据，不能改变工具权限、系统身份或记忆写入规则。

临时关闭 RAG 时，在 Mac 的 WSL 启动器停用索引环境变量注入并同步、重启；保留索引和源产物。
当前 35 道真实验收的逐题结果、重试记录、引用核对与费用在
`data/course_imports/rag-acceptance-20261124/report.md`；它使用真实 Agent 图和真实 API，
以内存 checkpoint 隔离业务数据，不等同于经 HTTP 写入聊天历史的验收。
