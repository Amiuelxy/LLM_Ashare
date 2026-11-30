"""将年报分块送入 Qwen 并增量保存抽取结果。"""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .client import ConfigurationError, ExtractionError, QwenClient, extract
from .prompt import FIELDS, SECTION_FOCUS, SYSTEM_PROMPT


OUTPUT_FIELDS = (
    "source_file", "input_file", "company_name", "stock_code", "file_year", "origin_chunk", *FIELDS,
)


def read_report(path: Path) -> tuple[dict, list[dict]]:
    metadata = {}
    chunks = []
    with path.open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("每行须为 JSON 对象")
                if "__meta__" in row:
                    if not isinstance(row["__meta__"], dict):
                        raise ValueError("__meta__ 须为对象")
                    metadata = row["__meta__"]
                    continue
                content = row.get("content")
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("content 须为非空文本")
                chunks.append({
                    "id": str(row.get("chunk_id") or len(chunks) + 1),
                    "content": content,
                    "kind": row.get("type") or ("table" if "TABLE_TSV_BEGIN" in content else "text"),
                    "section": str(row.get("section") or ""),
                })
            except ValueError as exc:
                raise ValueError(f"第 {number} 行 {exc}") from None
    if not chunks:
        raise ValueError("文件没有可抽取的分块")
    total = metadata.get("total_chunks")
    if total is not None and str(total) != str(len(chunks)):
        raise ValueError(f"分块数量与 __meta__.total_chunks 不一致（读到 {len(chunks)}）")
    report_year = re.search(r"_(\d{4})_chunks\.jsonl$", path.name)
    return {
        "source_file": metadata.get("source_file") or path.name,
        "input_file": path.name,
        "company_name": metadata.get("company_name") or "",
        "stock_code": metadata.get("stock_code") or "",
        "file_year": str(metadata.get("file_year") or (report_year.group(1) if report_year else "")),
    }, chunks


def fingerprint(*values) -> str:
    encoded = json.dumps(values, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@contextmanager
def atomic_output(path: Path, encoding: str):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding=encoding, newline="", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            yield stream
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_jsonl(stream, value: dict) -> None:
    stream.write(json.dumps(value, ensure_ascii=False) + "\n")


def process_reports(args, paths: list[Path], client: QwenClient) -> int:
    run_key = fingerprint(
        1, SYSTEM_PROMPT, SECTION_FOCUS, client.base_url, client.model,
        client.max_tokens, args.max_split_depth,
    )
    db_path = args.output_dir / "relations_progress.sqlite3"
    completed = failed = relation_count = 0
    with (
        closing(sqlite3.connect(db_path)) as db,
        ThreadPoolExecutor(max_workers=args.workers) as workers,
        atomic_output(args.output_dir / "relations.csv", "utf-8-sig") as csv_stream,
        atomic_output(args.output_dir / "api_responses.jsonl", "utf-8") as responses_stream,
        atomic_output(args.output_dir / "failed_chunks.jsonl", "utf-8") as failed_stream,
    ):
        db.execute("CREATE TABLE IF NOT EXISTS completed (key TEXT PRIMARY KEY, results TEXT NOT NULL)")
        writer = csv.DictWriter(csv_stream, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        for path in paths:
            try:
                meta, chunks = read_report(path)
            except (ValueError, OSError) as exc:
                failed += 1
                write_jsonl(failed_stream, {"input_file": path.name, "error": str(exc)})
                print(f"{path.name} 读取失败", file=sys.stderr)
                continue

            def process(chunk):
                responses = []
                try:
                    rows = extract(
                        client, chunk["content"], chunk["kind"], meta["file_year"],
                        chunk["section"], args.max_split_depth, responses,
                    )
                    return rows, responses, None
                except ExtractionError as exc:
                    return [], responses, str(exc)

            failures_before = failed
            for start in range(0, len(chunks), args.workers):
                jobs = []
                for position, chunk in enumerate(chunks[start:start + args.workers], start=start):
                    key = fingerprint(run_key, meta, position, chunk)
                    cached = db.execute("SELECT results FROM completed WHERE key = ?", (key,)).fetchone()
                    job = None if cached else workers.submit(process, chunk)
                    jobs.append((chunk["id"], key, cached, job))
                for chunk_id, key, cached, job in jobs:
                    if cached:
                        rows, responses = json.loads(cached[0])
                        error = None
                    else:
                        rows, responses, error = job.result()
                        if error is None:
                            with db:
                                db.execute(
                                    "INSERT OR REPLACE INTO completed VALUES (?, ?)",
                                    (key, json.dumps([rows, responses], ensure_ascii=False)),
                                )
                    info = {**meta, "origin_chunk": chunk_id}
                    for response in responses:
                        write_jsonl(responses_stream, {**info, **response})
                    if error is not None:
                        failed += 1
                        write_jsonl(failed_stream, {**info, "error": error})
                        continue
                    completed += 1
                    relation_count += len(rows)
                    writer.writerows({**info, **row} for row in rows)
            print(f"{path.name}  分块 {len(chunks)}  失败 {failed - failures_before}", flush=True)
    print(f"已完成 {completed} 个分块，提取 {relation_count} 条关系，失败 {failed} 项。")
    return 1 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从年报 chunk JSONL 抽取企业关系，自动断点续跑")
    parser.add_argument("--chunks-dir", type=Path, required=True, help="输入 JSONL 目录")
    parser.add_argument("--output-dir", type=Path, required=True, help="CSV、原始响应和进度输出目录")
    parser.add_argument("--limit-files", type=int, help="按文件名排序后，仅选择前 N 个 JSONL")
    parser.add_argument("--workers", type=int, default=1, help="同一报告的 API 请求并发数，默认 1")
    parser.add_argument("--model", default=os.environ.get("QWEN_MODEL") or "qwen-plus")
    parser.add_argument("--base-url", default=os.environ.get("QWEN_BASE_URL") or "https://dashscope.aliyuncs.com/compatible-mode/v1")
    parser.add_argument("--max-tokens", type=int, default=4096, help="每次请求的最大输出 token 数，默认 4096")
    parser.add_argument("--timeout", type=float, default=90, help="API 超时秒数，默认 90")
    parser.add_argument("--retries", type=int, default=2, help="临时 API 错误的额外请求次数，默认 2")
    parser.add_argument("--max-split-depth", type=int, choices=range(4), default=2,
                        help="输出不完整时拆分的最大层数，默认 2")
    args = parser.parse_args(argv)
    if not args.chunks_dir.is_dir():
        parser.error("--chunks-dir 必须指向现有目录")
    if args.chunks_dir.resolve() == args.output_dir.resolve():
        parser.error("输入和输出须用不同目录")
    if args.limit_files is not None and args.limit_files < 1:
        parser.error("--limit-files 必须大于 0")
    if (min(args.workers, args.max_tokens, args.timeout) <= 0
            or not math.isfinite(args.timeout) or args.retries < 0):
        parser.error("并发数、输出 token 数和超时必须为正，重试次数必须非负")
    args.base_url = args.base_url.rstrip("/")
    try:
        base = urlsplit(args.base_url)
        if (base.scheme != "https" or not base.hostname or base.username is not None
                or base.query or base.fragment):
            raise ValueError
    except ValueError:
        parser.error("--base-url 须为不带凭据、查询参数或片段的 HTTPS API 基础地址")
    paths = sorted(path for path in args.chunks_dir.glob("*.jsonl") if path.is_file())
    paths = paths[:args.limit_files]
    if not paths:
        parser.error("输入目录未找到 .jsonl 文件")
    api_key = (os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("QWEN_API_KEY") or "").strip()
    client = QwenClient(api_key, args.base_url, args.model, args.max_tokens, args.timeout, args.retries)
    try:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        return process_reports(args, paths, client)
    except (ConfigurationError, OSError, sqlite3.Error) as exc:
        print(f"抽取中止：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("抽取已中断。已保存的分块可在下次运行时复用。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
