# 课件 RAG 运行链路

后端启动时加载已验证的只读向量索引。用户提出课件问题后，现有教学 Agent 调用
`retrieve_course_context`，将当前问题通过 OpenRouter 的 `openai/text-embedding-3-large`
转换为 3072 维向量，在内存里做余弦相似度搜索，取前 20 个子块，再按命中顺序回取最多
4 个不同父块。工具正文、引用和元数据合计不超过 6000 个固定词表 token；放不下的父块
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
| 问题向量化和 Agent 工具 | `backend/app/rag/service.py` |
| 生命周期和 Agent 注入 | `backend/app/main.py`、`backend/app/agent/factory.py` |
| 每轮工具权限和次数限制 | `backend/app/agent/orchestrator.py` |
| 验收脚本 | `backend/scripts/check_course_rag.py` |

## 运行与验证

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

验收脚本默认只复用 30 个已缓存问题向量，在完整可用索引上计算召回；不调用 API。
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

运行时只在启动阶段读索引，单次提问只上传检索问题到 OpenRouter；选中的课件父块作为上下文
发送给现有 DeepSeek 聊天模型。课件正文是工具数据，不能改变工具权限、系统身份或记忆写入规则。

临时关闭 RAG 时，在 Mac 的 WSL 启动器停用索引环境变量注入并同步、重启；保留索引和源产物。
后续是否加 rerank，由真实候选召回与排序失败决定。此版本没有 rerank。
当前 35 道真实验收的逐题结果、重试记录、引用核对与费用在
`data/course_imports/rag-acceptance-20261124/report.md`；它使用真实 Agent 图和真实 API，
以内存 checkpoint 隔离业务数据，不等同于经 HTTP 写入聊天历史的验收。
