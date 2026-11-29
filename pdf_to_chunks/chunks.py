"""生成正文和表格 chunk，按清洗后的内容去重。"""

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import re
from typing import Any, Dict, List, Tuple

from .config import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    MIN_CHUNK_SIZE,
    SUBJECT_MASK_LABEL,
    TARGET_MERGE_CHARS,
)
from .masking import apply_mask_to_chunk
from .runtime import safe_print
from .text import clean_chunk_for_llm, norm_ws


def create_individual_table_chunks(
    tables: List[Dict[str, Any]], max_chunk_chars: int = 3000
) -> List[Tuple[str, str]]:
    """
    生成表格chunk，支持将多个小表格打包到同一个chunk中。
    这样可以减少总chunk数量。
    """
    if not tables:
        return []
    final_chunks = []
    current_batch_content = []
    current_batch_size = 0

    def clean_context_noise(ctx: str) -> str:
        if not ctx:
            return ""
        ctx = re.sub(r"--- PAGE \d+ ---", "", ctx)
        ctx = re.sub(r"\b[PAGE]\b", "", ctx)
        ctx = re.sub(r"第\s*\d+\s*页", "", ctx)
        ctx = re.sub(r"P\s*\d+", "", ctx)
        ctx = re.sub(r"\d+\s*/\s*\d+", "", ctx)
        lines = [ln.strip() for ln in ctx.splitlines() if len(ln.strip()) > 1]
        return " ".join(lines)

    def get_table_tsv(matrix):
        rows_text = []
        for row in matrix:
            clean_row = [re.sub(r"\s+", " ", str(c or "")).strip() for c in row]
            if any(clean_row):
                row_str = "\t".join(clean_row)
                row_str = re.sub(r"\t+", "\t", row_str).strip("\t")
                rows_text.append(row_str)
        return "\n".join(rows_text)

    for t in tables:
        ctx_before = clean_context_noise(t.get("context_before") or "")
        ctx_after = clean_context_noise(t.get("context_after") or "")
        table_tsv = get_table_tsv(t.get("table", []))

        if not table_tsv:
            continue

        # 构建单个表格块
        table_block = ""
        if ctx_before:
            table_block += f"【表格前文】: {ctx_before}\n"
        table_block += f"--- TABLE_TSV_BEGIN ---\n{table_tsv}\n--- TABLE_TSV_END ---"
        if ctx_after:
            table_block += f"\n【表格后文】: {ctx_after}"
        table_block += "\n" + "=" * 30 + "\n"

        # 清洗表格内容
        table_block = clean_chunk_for_llm(table_block, SUBJECT_MASK_LABEL)

        block_size = len(table_block)

        # 如果当前批次加上新表格会超过max_chunk_chars，且当前批次不为空，则输出当前批次
        if current_batch_size + block_size > max_chunk_chars and current_batch_content:
            full_text = "\n".join(current_batch_content).strip()
            h = hashlib.md5(full_text.encode("utf-8")).hexdigest()[:12]
            final_chunks.append((full_text, h))
            safe_print(
                f"[表格chunk打包] 输出打包chunk，包含 {len(current_batch_content)} 个表格，大小: {current_batch_size} 字符"
            )
            current_batch_content = []
            current_batch_size = 0

        # 添加当前表格到批次
        current_batch_content.append(table_block)
        current_batch_size += block_size

    # 处理剩余的表格
    if current_batch_content:
        full_text = "\n".join(current_batch_content).strip()
        h = hashlib.md5(full_text.encode("utf-8")).hexdigest()[:12]
        final_chunks.append((full_text, h))
        safe_print(
            f"[表格chunk打包] 输出最后打包chunk，包含 {len(current_batch_content)} 个表格，大小: {current_batch_size} 字符"
        )

    safe_print(f"[表格处理] 共生成 {len(final_chunks)} 个表格chunk（已打包合并）")
    return final_chunks


def split_text_into_chunks(text, chunk_size=3000, overlap=600):
    if not text or not isinstance(text, str) or len(text.strip()) < 10:
        return [], []
    c_size = int(chunk_size)
    c_overlap = int(overlap)
    if len(text) <= c_size:
        h = hashlib.md5(text.encode("utf-8")).hexdigest()[:12]
        return [text], [h]
    chunks = []
    hashes = []
    start = 0
    while start < len(text):
        end = start + c_size
        chunk_data = text[start:end]
        if chunk_data.strip():
            chunks.append(chunk_data.strip())
            hashes.append(hashlib.md5(chunk_data.encode("utf-8")).hexdigest()[:12])
        start += c_size - c_overlap
        if (c_size - c_overlap) <= 0:
            start += c_size
    return chunks, hashes


def is_table_chunk_text(chunk_text: str) -> bool:
    if not chunk_text:
        return False
    tab_cnt = chunk_text.count("\t")
    line_cnt = chunk_text.count("\n") + 1
    return tab_cnt >= 10 and line_cnt >= 5


@dataclass(frozen=True)
class Chunk:
    content: str
    content_hash: str
    section: str


def _group_tables_by_section(
    tables: list[dict], sections: list[dict]
) -> dict[int | None, list[dict]]:
    section_tables = defaultdict(list)
    for table in tables:
        try:
            page = int(table.get("meta", {}).get("start_page", 0) or 0)
        except (TypeError, ValueError):
            page = 0
        for index, section in enumerate(sections):
            if section["start_page"] <= page <= section["end_page"]:
                section_tables[index].append(table)
                break
        else:
            section_tables[None].append(table)
    return section_tables


def _remove_repeated_context(tables: list[dict], text: str) -> list[dict]:
    section_lines = {norm_ws(line) for line in text.splitlines() if line.strip()}

    def filter_context(context: str) -> str:
        return "\n".join(
            line
            for line in context.splitlines()
            if line.strip() and norm_ws(line) not in section_lines
        )

    return [
        {
            **table,
            "context_before": filter_context(table.get("context_before") or ""),
            "context_after": filter_context(table.get("context_after") or ""),
        }
        for table in tables
    ]


def generate_chunks(
    sections: list[dict], tables: list[dict], mask_mapping: dict[str, str]
) -> list[Chunk]:
    section_tables = _group_tables_by_section(tables, sections)
    chunks = []
    seen_hashes = set()

    def add_chunk(content: str, title: str, content_hash: str):
        if content_hash in seen_hashes:
            safe_print(f"[去重] 跳过重复 chunk，hash={content_hash}")
            return
        seen_hashes.add(content_hash)
        chunks.append(Chunk(content, content_hash, title))

    def add_text_chunk(content: str, title: str):
        masked = apply_mask_to_chunk(content, mask_mapping, SUBJECT_MASK_LABEL)
        cleaned = clean_chunk_for_llm(masked, SUBJECT_MASK_LABEL)
        digest = hashlib.md5(cleaned.encode("utf-8")).hexdigest()[:12]
        add_chunk(cleaned, title, digest)

    for index, section in enumerate(sections):
        title = section.get("title") or ""
        text = section.get("text") or ""
        if len(text.strip()) < MIN_CHUNK_SIZE:
            if text.strip():
                add_text_chunk(text.strip(), title)
            continue

        text_chunks, _ = split_text_into_chunks(
            text, chunk_size=CHUNK_SIZE, overlap=CHUNK_OVERLAP
        )
        for content in text_chunks:
            if len(content.strip()) > 50:
                add_text_chunk(content, title)

        assigned_tables = section_tables.get(index)
        if not assigned_tables:
            continue
        cleaned_tables = _remove_repeated_context(assigned_tables, text)
        for content, digest in create_individual_table_chunks(
            cleaned_tables, TARGET_MERGE_CHARS
        ):
            add_chunk(content, title, digest)

    for content, digest in create_individual_table_chunks(
        section_tables.get(None, []), TARGET_MERGE_CHARS
    ):
        add_chunk(content, "", digest)
    return chunks
