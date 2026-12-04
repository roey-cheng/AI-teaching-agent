# 按教学主题组织的父子切片

该流程读取现有解析、原生全文审计、已绑定的补充和最新审核决定，产出未发布的离线切片包。子块供未来检索；命中子块后，用 `parent_id` 取回完整主题。这里不创建 Embedding、向量索引或聊天服务。

## 模块与数据流

```mermaid
flowchart LR
  A[原解析与原生审计] --> B[chunk_inputs 来源校验]
  C[补充与审核决定] --> B
  B --> D[chunk_canonical 规范正文]
  D --> E[chunk_topics 主题规划]
  E --> F[chunk_split 父子切分]
  E <--> G[chunk_boundary_model 可选边界判断]
  F --> H[版本化文件包]
  I[外部已排序子块命中] --> J[chunk_resolve 回取]
  H --> J
```

- `chunk_inputs.py`：校验源 PDF、原解析缓存、原生审计、补充页和图片的绑定；旧审核只有在页绑定或保存快照验证通过时才生效。ID 使用各文档自身输入，其他课件的改变不影响该文档父子 ID。
- `chunk_canonical.py`：原生元素作为正文结构，`native_text` 不整页重复追加。对已核实且哈希绑定的等字片段，可精确恢复原生换行（真实样本第7页伪代码、第8页Java代码）；旧元素保存在覆盖记录中。已验证的全文补充明确覆盖原元素；图示、表格的平行表示不重复成为正文。
- `chunk_coverage_overrides.json`：现有16页补充的精确来源及字符范围映射；另有4页原图转录，以文件、页码、元素和图片哈希绑定，补充运行输出与箭头关系。原生正文和代码不重写，版本不匹配时失效；每项转录保留 `assistant_visual_transcription` 来源。
- `chunk_topics.py`：标题、页序、说明—代码—结果、题目—选项依赖；不同明确小节分别成为主题。跨页除明确续标记外，还接受相邻页一致的章节、具体标题与标题布局，或同一具体主题后紧接完全重复题述的代码例子。章节编号、泛化标题及中间新小节会阻止不可靠归并。续接证据绑定原内容ID并保存在 `continuation_links`；其余歧义交给可选AI或保留待确定。
- `chunk_boundary_model.py`：仅对歧义窗口请求已有内容ID的分组，单窗口不超过同一文档相邻4页；拒绝未知ID、漏项、重复分配、生成正文和破坏依赖的输出。
- `chunk_split.py`：父块目标1200、上限2400 tokens；子块目标256、上限512，包含文件/标题前缀，默认无重叠。按段句、完整表格行切分；无法证明安全的代码、图关系或题目完整保存为超长单元。
- `chunk_tokenizer.py`：仅加载本地 `tokenizers==0.23.3` 和 Qwen3 词表，关闭截断/填充，不加载权重、不联网。
- `chunk_pipeline.py`：原子生成文件包，输出前再次校验输入未变化；已有不同版本目录拒绝覆盖。
- `chunk_resolve.py`：验证文件哈希和父子关系，去重父块，按第一次命中顺序装入完整上下文，放不下时返回原因。

## 质量与回取约定

`quality` 标记正文的 usable / uncertain / pending / excluded；`boundary_state` 标记主题分组的 confirmed / provisional；所有产物 `publishable=false`。这三种状态含义独立，AI检查不能替代人工批准。

不确定文本与尚未识别的图片保存在 units/children/coverage 中，但不会伪装为默认可检索正文。父块有缺口时返回 `partial=true` 和 `gaps`。被人工排除的页或元素不会因补充全文而复活。原图片元素缺少转录不等于一定有重要信息遗漏，报告将它们列作待确定缺口，供后续自动化处理。

超长原子内容完整保留、`oversize=true`、`eligible=false`；本版不在任意字符处切代码。保守处理可能留下超长代码候选，是明确记录的限制，不是正文丢失。

切片包包含：

| 文件 | 用途 |
| --- | --- |
| manifest.json | 输入摘要、配置、词表、代码/分组版本、文件哈希、统计和成本 |
| units.jsonl | 规范正文与暂缓单元 |
| topics.jsonl | 分组计划、共享引用和边界状态 |
| parents.jsonl / children.jsonl | 父子正文、ID、来源、质量和关联 |
| coverage.jsonl | 每个原元素和补充的采用、覆盖、排除及原文证据 |
| issues.jsonl | 冲突、缺失、失效审核、模型延后、超长等明确记录 |
| report.md | 可读统计与示例；缺口页数与分组待确定页数可能重叠 |
| tokenizer/tokenizer.json | 可移植的本地计量资源，不包含模型权重 |

父块回取只接收已有命中，不产生检索结果：

```python
from pathlib import Path
from course_import.chunk_resolve import ParentResolver

resolver = ParentResolver(Path("data/course_imports/chunks-draft"))
result = resolver.resolve_parents(
    [{"child_id": "child_...", "snapshot_id": "snapshot_..."}],
    snapshot_id="snapshot_...",
    max_context_tokens=6000,
    max_parents=4,
)
```

每条命中必须携带当前 snapshot_id。混合版本、未知子块和损坏文件直接拒绝；不自动改成另一个版本。同父块只出现一次，保留全部命中排名、来源范围及上下文位置。预算按拼接后的实际文本计算，父块、代码、表格均不截断。

## 华硕运行

代码只在 Mac 的当前 `dev` 目录编辑，执行 `python3 tools/wsl_dev/local.py sync` 后在 WSL 运行以下命令。数据与环境目录不通过源码同步工具传输。下面的路径均为 WSL；不会修改业务 MySQL。

独立轻量环境：`/home/ruyi/.local/share/ai-teaching-runtime/course-chunk-venv`。依赖见 `requirements-chunking.txt`，可用 `uv pip install --python <该环境>/bin/python -r tools/course_import/requirements-chunking.txt` 安装。

固定词表：

- 模型：`Qwen/Qwen3-Embedding-0.6B`
- 提交：`97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`
- tokenizer.json SHA256：`def76fb086971c7867b829c23a26261e38d9d74e02139253b38aeb9df8b4b50a`
- [官方固定提交资源](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B/resolve/97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3/tokenizer.json)，只需该文件。

规则/缓存模式默认不调用模型：

```bash
PYTHONPATH=tools/course_import/src \
/home/ruyi/.local/share/ai-teaching-runtime/course-chunk-venv/bin/python \
  -m course_import.cli chunk \
  --audit data/course_imports/native-audit-20261123 \
  --repaired data/course_imports/gap-fill-20261124/repaired \
  --preservation data/course_imports/gap-fill-20261124/preservation-check.json \
  --tokenizer /home/ruyi/.local/share/ai-teaching-runtime/chunk-tokenizer/tokenizer.json \
  --config tools/course_import/chunking-config.json \
  --boundary-state data/course_imports/chunk-boundaries-20261124 \
  --output data/course_imports/chunks-draft
```

样本增加多个 `--include 'JTable.pdf'` 等文件名；完整批次省略 include，只读25份PDF，PPTX暂缓。输出目录已有不同快照时选新目录，保留旧产物。

显式允许边界模型时增加 `--allow-model --pricing tools/course_import/chunking-pricing.json`，凭据通过进程环境 `DEEPSEEK_API_KEY` 注入，不写源码、不打印。使用官方 `deepseek-flash`，关闭 thinking，仅发送必要文字/结构/ID。

样本、全批和重跑必须共用一个 `--boundary-state` 目录：请求数和费用预留持久保存；包括重试最多20次、估算最多$0.10。单次调用之前保守预留输入及最大输出费用，返回usage后记账；无usage的失败保留预留。不通过换目录绕过试跑预算。价格缺失、无效或过期时只复用缓存并保守分组。[官方价格来源](https://api-docs.deepseek.com/quick_start/pricing/)。

回取命令：

```bash
PYTHONPATH=tools/course_import/src \
/home/ruyi/.local/share/ai-teaching-runtime/course-chunk-venv/bin/python \
  -m course_import.cli resolve --bundle data/course_imports/chunks-draft \
  --hits /tmp/ranked-child-hits.json --snapshot-id snapshot_... \
  --output /tmp/resolved-context.json
```

`hits` 是JSON数组，元素包含 `child_id` 和 `snapshot_id`。输出放在切片包外，避免污染哈希清单。

## 验证与回退

真实材料验收先运行 `Lab03Slides_Loops_static_methods.pdf`：第6–8页哨兵循环、第10–11页for循环、第35–36页方法模块，分别形成跨页父块。验收检查完整正文和图中输出/关系、相邻新主题没有混入、子块命中回取、重复命中去重及预算不足时整块跳过。下面生成静态对照报告，直接显示原页、完整父块与真实子块；它不要求用户逐页审核，也不启动服务：

```bash
PYTHONPATH=tools/course_import/src <切片环境>/bin/python \
  -m course_import.chunk_examples \
  --bundle data/course_imports/chunks-real-sample-20261124-v2 \
  --original-pages data/course_imports/cross-page-proof-20261124/original-pages \
  --output data/course_imports/cross-page-proof-20261124/sample-v2
```

三组实际材料通过后才生成全量，并在全量包上重复同一验收。`comparison.html` 内嵌原页图像，可离线打开；`comparison.json` 保存完整父子记录和回取结果。测试中的给定命中不等同于语义检索。图中补充不替原课件生成原本不存在的程序代码。

2026-11-24 实际运行：`chunks-cross-page-20261124` 包含25份PDF、623页，962个父块、2611个子块（1549个默认可用），实际跨页父块5个。三组真实验收、20组真实给定命中回取通过，重跑复用相同快照，163项既有输入哈希未变。另有209页涉及待确定分组；报告中的图片缺口包括标志及重复截图，不能把全量生成解释成全部内容已验证完整。对照和验收明细位于 `data/course_imports/cross-page-proof-20261124/full/`。本次修正无新增外部模型请求。

WSL中运行 `PYTHONPATH=tools/course_import/src CHUNK_TEST_TOKENIZER=<固定词表路径> <切片环境>/bin/python -m pytest tools/course_import/tests/test_chunk*.py`。用例包括真实16页绑定、JTable纠错、分组、依赖、未知ID、重试账本、确定性、来源失效、超长、表格行和20组给定子块命中的回取；这不等同于语义检索准确率。

生成仅写新切片包与边界客户端自己的缓存账本。回退只需选择旧snapshot目录；原解析、审核、数据库和服务不受影响。更换tokenizer或切片策略会生成新版本；原有子块ID不能混入新版本。

## Embedding 前核验

`prepare-embedding` 在整批核验通过后才导出候选子块及对应父块；不会生成向量、下载模型权重或连接数据库。仍有教学正文缺口或主题分组未确定时，命令返回 2，不能用“已有部分可用”冒充整批就绪。

```bash
PYTHONPATH=tools/course_import/src \
/home/ruyi/.local/share/ai-teaching-runtime/course-chunk-venv/bin/python \
  -m course_import.cli prepare-embedding \
  --bundle data/course_imports/已核实的切片版本 \
  --source data/course_materials \
  --output data/course_imports/独立的embedding输入包
```

核验包括原 PDF 哈希、所有内容单元的归属、父子正文与来源片段一致、强依赖完整、词表及长度预算。纯标题与明确排除的装饰保留追溯记录，不进入索引。原课件自身的错误或歧义通过 `source_warnings` 随父块回取；不能把它们当成已经由人工批准的修订。

图片处理先复用原生全文，再做本地 OCR。OCR 字词匹配只生成核对候选，不证明箭头、勾叉、表格关系已经覆盖。与原图逐项核实的结构转录保存在独立的来源绑定文件中；能从原生全文定位的文字和代码保存精确 `native_span`，不交由模型改写。所有原解析与审核记录保持不变。

`ocr_remaining_images.py` 仅在 WSL 使用已安装的本地 OCR，缓存按图片字节及引擎版本绑定。`recover_remaining_images.py` 默认只准备本地页图和清单；没有 `--allow-model` 不读取 API 凭据、不发送课件。外部视觉补充须有覆盖实际发送页码的用户授权，独立累计预算为 $0.30，原边界规划账本不重置。
