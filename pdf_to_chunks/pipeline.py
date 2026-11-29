"""在工作进程中处理年报，由主进程统一记录处理进度。"""

from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
import multiprocessing
from pathlib import Path
import time
import traceback
from typing import Literal

from .chunks import generate_chunks
from .config import BatchConfig, SUBJECT_MASK_LABEL
from .masking import (
    extract_company_info,
    load_csmar_df,
    mask_glossary_aliases,
    mask_subject_company_only,
)
from .pdf import process_pdf_with_pdfplumber
from .runtime import (
    is_exit_signaled,
    register_stop_handlers,
    restore_stop_handlers,
    safe_print,
    set_stop_flag,
)
from .storage import append_jsonl, load_state, save_chunks_to_jsonl, save_state
from .text import (
    clean_repetitive_headers_footers,
    merge_toc_sections,
    split_into_sections,
)


@dataclass(frozen=True)
class FileResult:
    status: Literal["processed", "skipped", "deferred"]
    reason: str = ""
    chunks: int = 0
    write_error: str | None = None


def process_single_pdf(path: Path, config: BatchConfig) -> FileResult | None:
    if is_exit_signaled():
        return None

    filename = path.name
    started_at = time.perf_counter()
    safe_print(f"[PDF] 开始处理 {filename}")
    company_name, stock_code, file_year = extract_company_info(filename)
    if not company_name or not stock_code:
        safe_print(f"[PDF] 无法从文件名提取公司信息: {filename}")
        return FileResult("skipped", reason="bad_filename_parse")

    try:
        extracted = process_pdf_with_pdfplumber(str(path))
        if extracted.get("extraction_failed"):
            safe_print(f"[PDF] {filename} 提取失败: {extracted.get('extraction_reason')}")
            return FileResult("deferred", reason="extraction_failed")
        if is_exit_signaled():
            return None

        doc_text = extracted["doc_text"]
        masked_text, tables, mask_mapping = mask_subject_company_only(
            doc_text,
            extracted["tables"],
            company_name,
            stock_code,
            file_year,
            excel_path=config.csmar_excel,
        )
        if file_year:
            masked_text = clean_repetitive_headers_footers(
                masked_text, SUBJECT_MASK_LABEL, file_year
            )
        masked_text = mask_glossary_aliases(doc_text, masked_text, tables, mask_mapping)

        sections = merge_toc_sections(
            split_into_sections(masked_text, extracted["line_page"])
        )
        chunks = generate_chunks(sections, tables, mask_mapping)
        if not chunks:
            safe_print(f"[PDF] {filename} 没有生成 chunk")
            return FileResult("processed", chunks=0)

        try:
            output_path = save_chunks_to_jsonl(
                filename,
                company_name,
                stock_code,
                file_year,
                chunks,
                mask_mapping,
                config.output_dir,
            )
        except (OSError, ValueError) as error:
            safe_print(f"[JSONL] {filename} 写入失败: {error}")
            return FileResult(
                "deferred", reason="save_jsonl_failed", write_error=str(error)
            )
        elapsed = time.perf_counter() - started_at
        safe_print(
            f"[PDF] {filename} 写入 {len(chunks)} 个 chunk，用时 {elapsed:.1f}s。{output_path}"
        )
        return FileResult("processed", chunks=len(chunks))
    except Exception:
        safe_print(f"[PDF] {filename} 处理异常")
        traceback.print_exc()
        return FileResult("deferred", reason="exception")


def _init_worker(config: BatchConfig, stop_flag):
    set_stop_flag(stop_flag)
    register_stop_handlers()
    load_csmar_df(config.csmar_excel)


def _record_result(config: BatchConfig, state: dict, filename: str, result: FileResult):
    entry = {"ts": datetime.now().isoformat()}
    if result.status == "processed":
        entry["chunks"] = result.chunks
    else:
        entry["reason"] = result.reason
    state.setdefault(result.status, {})[filename] = entry
    if result.write_error is not None:
        append_jsonl(
            config.failed_files_log,
            {
                "stage": "save_jsonl_failed",
                "filename": filename,
                "error": result.write_error,
            },
        )
    save_state(config.progress_file, state)


def process_batch(config: BatchConfig) -> tuple[dict, bool]:
    config.output_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(config.progress_file)
    completed = state.get("processed") or {}
    candidates = sorted(
        path
        for path in config.input_dir.iterdir()
        if path.is_file()
        and path.suffix.lower() == ".pdf"
        and path.name not in completed
    )
    if not candidates:
        safe_print("[批处理] 没有待处理的 PDF")
        return state, False

    safe_print(f"[批处理] 待处理 {len(candidates)} 份 PDF，最多使用 {config.workers} 个进程")
    context = multiprocessing.get_context()
    # 信号处理函数只写入共享标志，避免在信号回调期间等待锁。
    stop_flag = context.RawValue("b", False)
    set_stop_flag(stop_flag)
    previous_handlers = register_stop_handlers()
    cancelled = False
    try:
        with ProcessPoolExecutor(
            max_workers=min(config.workers, len(candidates)),
            mp_context=context,
            initializer=_init_worker,
            initargs=(config, stop_flag),
        ) as executor:
            futures = {
                executor.submit(process_single_pdf, path, config): path.name
                for path in candidates
            }
            for future in as_completed(futures):
                if is_exit_signaled() and not cancelled:
                    safe_print("[批处理] 收到停止信号，正在保存已完成的进度")
                    for pending in futures:
                        pending.cancel()
                    cancelled = True
                if future.cancelled():
                    continue
                filename = futures[future]
                try:
                    result = future.result()
                except Exception as error:
                    safe_print(f"[批处理] {filename} 的工作进程异常: {error}")
                    result = FileResult("deferred", reason="exception")
                if result:
                    _record_result(config, state, filename, result)
        return state, is_exit_signaled()
    finally:
        restore_stop_handlers(previous_handlers)
        set_stop_flag(None)
