# 课件 RAG 本地 Milvus 迁移

本次在 WSL 上迁移子块向量检索，复用已验收的 3072 维向量与对应快照。原设计见 [课程资料数据库设计](../specs/2026-09-18-ai-coding-assistant-database-design-zh.md)。

1. 使用独立 Docker Compose 项目启动带持久存储的 Milvus，服务端口绑定到本机。
2. 在 `backend/app/rag/milvus.py` 提供一次性导入命令。校验本地索引、稳定 ID 和远端数据后开放查询，重复导入同一快照应得到同一组记录。
3. 在 `backend/app/rag/index.py` 和 `service.py` 将配置了 Milvus 的查询送到对应的集合，用现有父块映射和页码逻辑构造上下文。集合与快照不匹配时报告错误。
4. 在 `backend/scripts/compare_course_rag_milvus.py` 使用 30 个缓存问题向量逐题比较 NumPy 与 Milvus 的前 20 个子块、父块与引用。同时记录各自的标注命中数。通过后启用本地后端，验证就绪状态并记录回退步骤。
