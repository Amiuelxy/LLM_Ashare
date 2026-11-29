# LLM_Ashare · A 股年报 PDF 分块

将 A 股上市公司年报中的正文和表格整理为 JSONL chunk，用于后续的大模型信息抽取。

## 运行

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

## 处理流程

1. 使用 pdfplumber 提取线框表格和正文，记录正文行及表格对应的页码。表格依次经过同页合并、跨页小表格合并，以及股东、客户或供应商关键词触发的合并。
2. 将主体公司全称、简称和预设代词替换为 `上市公司Z`，清洗页眉和页脚，再从原始正文的释义中提取额外代称并更新掩码。
3. 识别年报章节和目录，合并识别出的目录段，按表格起始页将表格关联到章节。
4. 正文以 2,750 字符的窗口分块，相邻窗口重叠 150 字符。表格按 2,000 字符的目标大小打包，超长单表保留成块。清洗完成后按内容哈希去重。
5. 为每份生成了 chunk 的 PDF 写入一个 `*_chunks.jsonl`。

## 输出

首行的 `__meta__` 记录来源、公司信息、chunk 数量和掩码映射。后续每行包含 `chunk_id`、`chunk_hash`、`type`、`section` 和 `content`。

输入目录中的 `pdf_to_chunks_progress.json` 保存处理进度。再次运行时会跳过其中已完成的文件名。
如需更换输出目录并重新生成同一批文件，请备份进度文件后移出输入目录。
输出写入异常可在输入目录的 `pdf_to_chunks_failed.jsonl` 中查看。

## 代码结构

| 模块 | 职责 |
| --- | --- |
| `pdf.py` | PDF 提取、表格清洗与合并 |
| `masking.py` | 公司信息识别、CSMAR 简称查询和主体掩码 |
| `text.py` | 正文清洗、章节与目录识别 |
| `chunks.py` | 正文分块、表格打包、内容去重 |
| `pipeline.py`、`storage.py` | 并行处理、JSONL 输出与断点续跑 |
