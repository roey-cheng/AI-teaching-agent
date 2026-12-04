# 离线课件导入器 · 第一阶段

只做「盘点 → 原生解析 → 规则分流 → 人工检查报告」。不是完整 RAG：没有执行 OCR、视觉 API、Embedding、数据库写入或自动发布。`publishable` 始终为 `false`。

从仓库根目录运行（macOS / Linux，Python 3.12–3.14）：

```bash
uv sync --project tools/course_import --locked
uv run --project tools/course_import course-import run \
  --source data/course_materials \
  --output data/course_imports/phase1 \
  --library course-materials
```

安装依赖需要网络。解析子进程关闭网络和远程模型服务，不读取项目 `.env`，不继承 API Key。PDF 使用本地 Docling 布局和表格模型，必须事先准备模型缓存；缺少缓存会失败，不会偷偷联网下载。初次在新机器准备缓存时，可单独执行官方工具（这一步会下载模型，不是付费推理）：

```bash
uv run --project tools/course_import docling-tools models download layout tableformer
```

不安装/调用 Keynote、PowerPoint、LibreOffice，不执行课件代码、宏或外链。PPTX 不转换整页图片；PDF 的 Docling 图片提取会使用内部 PDF 页面图像，这不需要桌面应用，也不执行 OCR。

## 小批试跑

```bash
uv run --project tools/course_import course-import run \
  --output data/course_imports/phase1-samples \
  --include DesignPatterns_CompositePattern.pptx \
  --include Java_GUI_MouseHandling_AdapterClasses.pptx \
  --include TemplateMethodDesignPattern.pdf
```

`--include` 是相对于输入目录的精确路径，可以重复。未找到指定文件时退出，不会悄悄扩大处理范围。

## 分步与重跑

```bash
# 只扫描、计算哈希、记录页数和拒绝原因
uv run --project tools/course_import course-import inventory --output data/course_imports/phase1
# 按现有清单解析；失败的文件重试，完整且匹配的缓存复用
uv run --project tools/course_import course-import parse --output data/course_imports/phase1
# 不重新解析，仅重建报告
uv run --project tools/course_import course-import report --output data/course_imports/phase1
```

输入文件发生修改后，用 `run` 或 `inventory` 更新清单；直接 `parse` 会拒绝哈希变化。清单中的 `--timeout` 在 `inventory/run` 时确定，默认每份文件 300 秒；此超时覆盖解析子进程，不覆盖清单扫描。串行处理，不同文件失败相互隔离；同一输出目录禁止两个导入进程同时运行。退出码 1 表示失败或存在拒绝文件。

缓存由文件内容、格式、依赖版本、导入器源码与配置共同决定。完成标记保存 JSON/图片的哈希，缺失或损坏则重建；旧损坏结果保存在 `.invalid-*`，中断/失败残留保存在 `.partial-*`，不会当作完整结果使用。`objects/` 是派生缓存而非原始资料备份。

本地 Docling 模型权重不包含在 Git 或缓存指纹中；如果手动更换了权重缓存，请使用新的 `--output` 目录重新解析，避免沿用旧模型结果。

## 离线原生文字补全

在 WSL 活跃项目根目录运行下面的命令，直接读取 PDF 原生文字层并与既有解析结果对照，不重跑 Docling，不执行 OCR 或任何模型/API 调用：

```bash
PYTHONPATH=tools/course_import/src \
  ~/.local/share/ai-teaching-runtime/review-validation-venv/bin/python \
  -m course_import.native_audit \
  --source data/course_materials \
  --parsed data/course_imports/phase1 \
  --output data/course_imports/native-audit-20261123
```

结果写入独立派生目录，包含原生全文、文字对照、优先缺口清单和补全文字的文档；原解析缓存、原图和审核数据均不改动。派生文档的图片路径仍引用原解析目录中 `base_object` 对应对象下的资源，不相对于新的派生文档目录解析。原结果完全没有文字的页面可补入无坐标的原生全文；部分文字的差异只保留为候选，不盲目拼接正文，也不等于已确认缺失。文字匹配不证明图意、表格结构、可见性或阅读顺序完整，结果仍不可发布。

## 优先缺口补充结果

`data/course_imports/gap-fill-20261124/` 保存本轮 16 页的原页预览、页码与文件哈希，以及 AI 对照原图生成的表格、图中关系和不确定项。原生文字继续复用已有结果；这批需要补充的是图中的结构化内容。

`gap_repair` 校验这些补充记录与原文件、原生提取版本的对应关系，输出独立派生文档：

```bash
PYTHONPATH=tools/course_import/src \
  ~/.local/share/ai-teaching-runtime/review-validation-venv/bin/python \
  -m course_import.gap_repair \
  --source data/course_materials \
  --audit data/course_imports/native-audit-20261123 \
  --batch data/course_imports/gap-fill-20261124 \
  --output data/course_imports/gap-fill-20261124/repaired
```

在 WSL 运行。派生页的 `supplemental_extractions` 保存补充内容及来源；原元素、原生全文和人工审核状态保持不变。`ai_checked` 表示 AI 已对照原图，仍不等于人工验收或整份课件完整。存在不确定项时单独标记；仅建议 OCR 而没有实际结果的记录保持待处理状态。

本模块负责校验和汇总，不发起 OCR 或外部模型调用。本轮新增外部 API 调用为零；当前助手视觉处理和开发对话的 token 没有独立计量，不能据此宣称总模型成本为零。16 页只覆盖已有优先清单，未证明其余页面完整，也未接入 chunking 或检索。

本地 OCR 对照工具 `ocr_probe` 在 WSL 独立环境 `~/.local/share/ai-teaching-runtime/course-ocr-venv` 运行；本轮实测版本为 RapidOCR 3.10.0 / ONNX Runtime 1.32.0，不修改后端或审核台依赖：

```bash
PYTHONPATH=tools/course_import/src \
  ~/.local/share/ai-teaching-runtime/course-ocr-venv/bin/python \
  -m course_import.ocr_probe \
  --batch data/course_imports/gap-fill-20261124 \
  --pages p01,p03,p04,p05,p06 \
  --output data/course_imports/gap-fill-20261124/ocr-probe-new
```

输出包含裁剪区域、文字框坐标、识别置信度和耗时；输出目录必须不存在，以保留已有证据。它只验证文字识别，不自动恢复表格行列，也不替换视觉补充。实际对照结论保存在批次目录的 `results.md` 与 `ocr-assessment.json`；OCR 分数不作为内容完整性的证明。依赖与用法来源：[RapidOCR 官方项目](https://github.com/RapidAI/RapidOCR)。

## 看哪里

| 输出 | 用途 |
|---|---|
| `manifest.json` | 相对文件名、SHA-256、页数、状态、错误码、缓存位置 |
| `report.html` | 用浏览器打开；点击文档，再展开页码检查 |
| `report.md` | VS Code 用 `⇧⌘V` 预览（Windows/Linux：`Ctrl+Shift+V`） |
| `document-*.html/md` | 原文、代码块、图片、坐标、元素 ID、警告和分流理由 |
| `objects/<key>/result.json` | 规范化结果，每页/每元素可定位；未审核 |
| `objects/<key>/docling.json` | Docling 原始结构（去掉内嵌图片、URI；图片单独存储） |
| `objects/<key>/assets/` | 按内容哈希命名的图片；不是模型解释 |

PDF 的 `native_images` 另外保留文件里的原始图像流。若 Docling 没把它保留为 picture，报告会补出图片并标记；图片型表格因此不会只剩一个空表格。原始图像流可能不包含页面裁剪、遮罩或组合变换，不能直接当作最终页面画面。已匹配到 Docling 图片的原始流保存在 JSON 中，不重复展开显示；位置匹配也只是来源线索，不代表内容已审核。

## 人工审核工作台

不要在编辑器里阅读 `report.html` 源代码。当前审核入口是 Mac 的 <http://127.0.0.1:59642>，通过 SSH 转发到华硕 WSL 的 `127.0.0.1:18765`；Mac 只编辑代码和浏览页面。首次打开需使用含临时访问令牌的完整链接，保留 `#token=...`，不要公开分享。

**当前开发机入口与重启：** 活跃目录是 WSL `/home/ruyi/projects/AI-teaching-agent-runtime`，读取其中的 `data/course_materials` 和 `data/course_imports/phase1`，今后的决定只写入 WSL。当前审核进程独立在后台运行，不是 systemd 服务，也不会随开机自动启动。启动日志及该次启动的新令牌位于 WSL `~/.local/share/ai-teaching-runtime/course-review/server.log`，PID 文件在同目录；Mac 隧道控制 socket 为 `/private/tmp/ai-teaching-course-review.sock`。

需要重启时，先确认原审核进程已停止，再在 **WSL 终端**使用下面的启动入口（前台运行，`Ctrl+C` 停止；启动输出会给出新令牌）：

```bash
cd /home/ruyi/projects/AI-teaching-agent-runtime
PYTHONPATH=tools/course_import/src \
  /home/ruyi/.local/share/ai-teaching-runtime/review-validation-venv/bin/python \
  -m course_import.cli review \
  --source data/course_materials \
  --output data/course_imports/phase1 \
  --port 18765 --no-open
```

这个轻量环境用于读取既有解析缓存，不代表完整 Docling 解析环境已经安装。普通代码同步不复制 `data/`。Mac 的原课件、解析结果和决定现在是切换备份，不应重新作为活跃审核台写入；切换前的 14 项决定已原样校验，备份保存在 Mac 项目下 `data/course_imports/phase1/review-backups/before-v2-20261123T110602Z/`。

左侧是 PDF 原页预览，右侧同时显示真正提取出的文字、代码、表格和图片。图片里看得见字，不表示这些字已经提取成文字。PPTX 左侧仍是按原生坐标重建的结构预览，不启动 Office 软件，也不等同于 PowerPoint 的最终画面；可见性和复杂布局需对照原文件确认。点击内容旁的“在原页定位”可以查看其位置，文字汇总保留提取出的换行。

逐项核对时只需选择四个按钮之一，点击后立即保存：

- **内容正确**：保留这项内容。
- **需要补充**：发现漏字、表格缺内容、图意缺失等问题，可备注具体位置。
- **不需要**：排除装饰、重复校徽或不应用于检索的内容。
- **暂不确定**：留下待复核项，不必马上判断。

“补识别文字、解释这张图、结合整页解释”放在可选处理建议中，只记录意向，不执行 OCR 或模型请求。“相同图片都不需要”按图片哈希作用于引用该图片的各页，也可以撤销。现有整页、元素和同图决定及备注继续保留；生效优先级为 **元素决定 → 同图决定 → 旧整页意向**。旧整页决定单独展示，不要求再给整页选择一次技术处理方式。

默认查看待核对且优先级至少 90 的页面。筛选可切换“已核对，待补处理”或“全部页面”，也可取消高优先级限制。未触发检查规则不代表内容无误。“只看未确认内容”默认关闭；开启后隐藏的内容仍计入整页进度。快捷键 `j` / `k` 对应先跳过/上一页，跳过不会保存为已核对。

开启“全部内容逐项确认后自动下一页”时，只有本页**所有元素都有元素级或同图决定**才自动完成并前进；旧整页决定不计作逐项确认。有待补充项也可以完成这一轮核对，但页面仍保留在“已核对，待补处理”。尚未逐项看完时，可明确点击“保存待处理并下一页”，将本页核对状态单独记录为已核对，同时保留未确认数量和后续问题。空结果、空表格、缺失文字或尚未理解的教学图不会因此成为提取合格的内容。

元素备注随该项按钮选择保存；“本页核对备注”在完成本页时保存，包括最后一项触发的自动下一页。保存失败时停留在当前页，未成功保存的决定不会计入进度。可从筛选返回已核对页，修改决定或点击“重新核对”。“已核对页数”只描述审核进度，“待补处理页数”描述仍需补充的内容，两者都不表示已经执行补提取或发布。

内容决定仍保存到 schema 1 的 `review-decisions.json`，不改原解析结果；独立的 `review-progress.json` 保存主动完成/重新核对状态、页备注，以及源文件哈希、解析结果哈希和相关决定的签名，用于识别核对记录是否仍对应当前内容。旧决定保留可查；已有进度绑定的课件或解析版本变化后需要重新核对。不要把 `checked` 或界面中的“已核对”当成 `publishable`：目前没有执行 OCR、视觉模型、Embedding、数据库写入或 RAG 发布，解析结果仍未发布。

审核工作台仅监听 WSL 回环地址，使用临时访问令牌；它是私有管理员工具，不是公网上传或多人协作系统。旧服务继续使用旧页面；新版页面连接到不支持新版协议的服务时会提示只读，需使用新版服务入口。

HTML 是静态离线报告，转义文本、禁止脚本和远程资源；原始课件和所有报告默认 Git 忽略，不提交、不上传。不记录设备信息或本地绝对路径。报告包含课程原文，仍应视为私有资料。

## 分类是怎么判断的

- 原生文字/表格：直接取文件里的结构，不用 OCR。疑似代码根据关键词和语法符号识别，只加标签，不改源码。
- 独立图片候选：有图片、未发现文字重叠/同组对象；**不表示已理解图或已确认可独立使用**。
- 组合画面候选：图片与文字重叠、同组，或有连接线/自由线条；PDF 中较多矢量线条也会触发。装饰线可能误报。
- 扫描候选：PDF 原生文字少于 80 字符、最大图片覆盖至少 55% 页面积；也可能只是整页示意图，需要人工分辨。
- 可见性存疑：白色文字、越界、旋转、隐藏对象、图片裁剪等。保留原文并警告；不会悄悄作为正文使用。
- 隐藏页/演讲备注：保存但默认排除。重复小图只标记可能是装饰，不自动删除。

这些规则不是准确率承诺，也不互斥。只有人工检查/后续步骤才能决定 OCR、看图或重建画面。页码从 1 开始；坐标为归一化左上角 `[left, top, right, bottom]`。PPTX 保留文本框边界和组层级，**元素顺序不等于已验证的阅读顺序**。

## 已知边界

本阶段不还原 PPT 动画步骤、SmartArt 语义、复杂公式、主题字体的最终可见性或所有 Office 绘图效果。白色文字不一定不可见，因此只标记不删除。PDF 表格结构可能识别错误；图片型表格未 OCR，不保证有单元格文本。Docling 未保留的 PDF 图像/文字会产生页级检查提示，但提示不等于已找全遗漏。

文件大小/页数/ZIP 展开量有限制，禁止符号链接和宏，子进程有超时与网络保护，但这不是操作系统级安全沙箱。当前只用于本地可信课件，不应直接作为公网任意文件上传入口；未来线上化需额外隔离、资源配额和内容审核。

## 开发验证

```bash
uv run --project tools/course_import pytest tools/course_import/tests -q
uv run --project tools/course_import ruff check tools/course_import
uv run --project tools/course_import ruff format --check tools/course_import
```

测试使用临时合成文件和模拟解析结果，不需要课程原件或模型服务。实际课件验证结果保存在忽略目录，不属于测试固件。

## 父子切片入口

主题父子切片、来源校验、预算控制及离线回取的运行方式见 [CHUNKING.md](CHUNKING.md)。新增 `chunk` / `resolve` 命令读取已有产物，不重新解析PDF，不接入向量库或聊天。
