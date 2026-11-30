# LLM_Ashare · A 股年报企业关系提取

将 A 股年报的正文和表格整理为 JSONL 分块，并用 Qwen 提取有原文依据的企业关系。

## 1. 将 PDF 转为 JSONL 分块

在仓库根目录使用 Python 3.11 或以上版本。

```bash
python -m pip install -r requirements.txt
python -m pdf_to_chunks --input-dir ./reports --output-dir ./chunks
```

将 PDF 放在输入目录，建议使用 `证券代码_公司全称_年份.pdf`命名，例如 `123456_示例股份有限公司_2024.pdf`。
批处理默认最多使用 8 个进程，可用 `--workers` 调整。

如论文原流程使用了 CSMAR 公司简称表，在命令中追加 `--csmar-excel ./csmar.xlsx`。
Excel 通过 `Symbol` 与 `ShortName` 匹配股票代码和简称，并根据 `EndDate` 优先选择年报对应年份的记录。
省略该参数时，仍使用文件名中的公司全称、预设代词和从年报释义识别的代称。

### 分块流程

1. 使用 pdfplumber 提取线框表格和正文，记录正文行及表格对应的页码。表格依次经过同页合并、跨页小表格合并，以及股东、客户或供应商关键词触发的合并。
2. 将主体公司全称、简称和预设代词替换为 `上市公司Z`，清洗页眉和页脚，再从原始正文的释义中提取额外代称并更新掩码。
3. 识别年报章节和目录，合并识别出的目录段，按表格起始页将表格关联到章节。
4. 正文以 2,750 字符的窗口分块，相邻窗口重叠 150 字符。表格按 2,000 字符的目标大小打包，超长单表保留成块。清洗完成后按内容哈希去重。
5. 为每份生成了 chunk 的 PDF 写入一个 `*_chunks.jsonl`。

### 分块输出

首行的 `__meta__` 记录来源、公司信息、chunk 数量和掩码映射。后续每行包含 `chunk_id`、`chunk_hash`、`type`、`section` 和 `content`。

输入目录中的 `pdf_to_chunks_progress.json` 保存处理进度。再次运行时会跳过其中已完成的文件名。
如需更换输出目录并重新生成同一批文件，请备份进度文件后移出输入目录。
输出写入异常可在输入目录的 `pdf_to_chunks_failed.jsonl` 中查看。

## 2. 从分块抽取企业关系

抽取模块使用 Python 3.11+ 标准库，直接读取前一步的 JSONL，已有分块时可以从这一步开始。仓库中的 `examples` 目录也提供了一份虚构年报分块。
用运行环境的 `DASHSCOPE_API_KEY`（或 `QWEN_API_KEY`）提供阿里云百炼密钥，并在仓库根目录运行：

```bash
python -m extract_relations --chunks-dir ./chunks --output-dir ./relation_output
```

将 `--chunks-dir ./chunks` 替换为 `--chunks-dir ./examples` 可运行示例。调用会把年报分块文本发送到所配置的 API，并可能产生费用。
默认模型为 `qwen-plus`，可用 `--model` 或 `QWEN_MODEL` 指定模型 ID。默认使用中国内地的旧版 DashScope 兼容地址。
使用阿里云百炼工作空间专属域名或其他地域时，通过 `--base-url` 或 `QWEN_BASE_URL` 配置控制台提供的地址，例如 `https://<WorkspaceId>.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`。
[阿里云百炼兼容接口文档](https://www.alibabacloud.com/help/en/model-studio/qwen-api-via-openai-chat-completions)

可用 `--limit-files N` 只处理按文件名排序的前 N 份报告。`--workers` 控制同一份报告的分块并发数，默认 1。
运行在扫描完选定文件后退出，其他参数可用 `python -m extract_relations --help` 查询。

### 抽取输出与断点续跑

| 文件 | 内容 |
| --- | --- |
| `relations.csv` | 每行一条关联，保留来源、公司名称、证券代码、报告年度、原始分块编号和附录二的六个字段 |
| `api_responses.jsonl` | 模型原始文本和结束原因，含触发拆分的原始响应 |
| `failed_chunks.jsonl` | 当前运行中未完成的分块或无法读取的输入文件及错误 |
| `relations_progress.sqlite3` | 每个成功分块的结果及原始响应，用于续跑 |

提示词采用论文附录二的 `Subject`、`Related_company`、`Type`、`Evidence`、`Current`、`Substantive`，并参考附录三设置章节重点。
`Current` 表示报告年度内是否存续，`Substantive` 表示是否已实际发生。关系端点和证据保留分块中的主体掩码 `上市公司Z`，原公司名可在 `company_name` 中查阅。

使用相同输入、模型配置和输出目录重跑时，已校验并写入进度库的分块会复用，包括返回 `[]` 的分块。输出截断或不符合格式时，程序会尝试拆分正文或表格，临时网络错误及限流会重试。
失败的分块在下次运行中重试。每次正常结束时覆盖导出文件，内容对应本次所选输入，存在未完成项时退出码为 1。不同进程应使用各自的输出目录。
切换模型或修改输入后，程序按新配置和新分块计算进度。需要重新抽取全部分块时，可指定一个新的输出目录。

不调用真实 API 的验证命令：

```bash
python -m unittest discover -s tests
```

## 代码结构

| 模块 | 职责 |
| --- | --- |
| `pdf.py` | PDF 提取、表格清洗与合并 |
| `masking.py` | 公司信息识别、CSMAR 简称查询和主体掩码 |
| `text.py` | 正文清洗、章节与目录识别 |
| `chunks.py` | 正文分块、表格打包、内容去重 |
| `pipeline.py`、`storage.py` | 并行处理、JSONL 输出与断点续跑 |
| `extract_relations/prompt.py` | 论文附录的抽取提示词和章节重点 |
| `extract_relations/client.py`、`extract_relations/__main__.py` | Qwen 调用、解析、续跑及结果导出 |
