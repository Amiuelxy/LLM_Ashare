"""提取逐页正文和线框表格，按原规则合并表格。"""

from collections import defaultdict
import re
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import pdfplumber

from .config import TARGET_MERGE_CHARS
from .runtime import is_exit_signaled, safe_print

CONTEXT_LINES_BEFORE = 3
CONTEXT_LINES_AFTER = 3
MAX_MERGE_COUNT = 5


def normalize_cell_text(s: Optional[str]) -> str:
    if s is None:
        return ""
    t = str(s)
    t = t.replace("\u3000", " ").replace("\xa0", " ").replace("\u2002", " ")
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^[,，;；:\s]+", "", t)
    t = re.sub(r"[,，;；:\s]+$", "", t)
    return t


def safe_pdfplumber_open(pdf_path):
    try:
        return pdfplumber.open(pdf_path)
    except Exception as e:
        if "invalid float value" in str(e) or "Cannot set gray" in str(e):
            safe_print(f"[PDF处理] 标准打开失败，尝试备用方法...")
            try:
                return pdfplumber.open(pdf_path, laparams={"detect_vertical": False})
            except Exception as e2:
                safe_print(f"[PDF处理] 备用方法也失败: {str(e2)[:100]}")
                return pdfplumber.open(pdf_path, laparams={})
        raise


def clean_table_matrix(
    matrix: List[List[Any]], max_single_cell_len: int = 200
) -> List[List[str]]:
    cleaned = []
    seen = set()
    for row in matrix:
        norm_row = [normalize_cell_text(c) for c in row]
        nonempty_cells = [c for c in norm_row if c != ""]
        if len(nonempty_cells) == 0:
            continue
        if len(nonempty_cells) == 1 and len(nonempty_cells[0]) > max_single_cell_len:
            continue
        key = tuple(norm_row)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(norm_row)
    return cleaned


def merge_small_tables_same_page(
    tables_out: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """
    合并同页的所有表格（强制合并，不检查任何条件）
    """
    if not tables_out:
        return []

    pages = defaultdict(list)
    for t in tables_out:
        p = int(t.get("meta", {}).get("start_page", 0) or 0)
        pages[p].append(t)

    merged_all = []
    for p in sorted(pages.keys()):
        lst = pages[p]
        if not lst:
            continue

        # 强制合并同页的所有表格为一个
        merged_table_data = []
        merged_context_before_parts = []
        merged_context_after = ""

        # 收集所有表格的上下文和内容
        for idx, t in enumerate(lst):
            # 合并表格数据
            for row in t.get("table", []):
                merged_table_data.append(list(row))

            # 收集前文（第一个表格的before保留，其他的合并进来）
            if idx == 0:
                merged_context_before_parts.append(t.get("context_before", ""))
            else:
                # 将后续表格的上下文也作为前文的一部分
                if t.get("context_before"):
                    merged_context_before_parts.append(t.get("context_before", ""))

            # 最后一个表格的after作为最终的after
            if idx == len(lst) - 1:
                merged_context_after = t.get("context_after", "")

        # 合并元数据
        merged_meta = dict(lst[0].get("meta", {}))
        merged_meta["end_page"] = lst[-1].get("meta", {}).get("end_page", p)
        merged_meta["n_rows"] = len(merged_table_data)
        if merged_table_data:
            merged_meta["n_cols"] = max(len(row) for row in merged_table_data)
        merged_meta["merged_from_same_page"] = len(lst)

        merged_context_before = "\n".join([c for c in merged_context_before_parts if c])

        merged_entry = {
            "meta": merged_meta,
            "context_before": merged_context_before,
            "context_after": merged_context_after,
            "table": merged_table_data,
        }
        merged_all.append(merged_entry)

        if len(lst) > 1:
            safe_print(
                f"[同页合并] 第{p}页强制合并了 {len(lst)} 个表格，总行数: {len(merged_table_data)}"
            )

    return merged_all


def merge_small_tables_across_pages(
    tables_out: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """
    跨页合并小表格（更激进的合并，降低门槛）
    """
    if not tables_out:
        return []

    # 降低合并门槛，让更多表格被合并
    min_merge_chars = 400

    merged_all = []
    i = 0
    total = len(tables_out)

    while i < total:
        cur = tables_out[i]

        def table_char_count(t):
            ctx_before = (t.get("context_before") or "") or ""
            ctx_after = (t.get("context_after") or "") or ""
            rows = t.get("table", []) or []
            tsv = "\n".join(
                [
                    "\t".join([("" if c is None else str(c)).strip() for c in row])
                    for row in rows
                ]
            )
            return len(ctx_before) + len(tsv) + len(ctx_after)

        cur_count = table_char_count(cur)

        # 降低门槛：小于400字才尝试合并
        if cur_count >= min_merge_chars:
            merged_all.append(cur)
            i += 1
            continue

        buf = [cur]
        total_chars = cur_count
        cnt = 1
        j = i + 1

        # 依次合并后续表格，受表格数和总字符数限制。
        while j < total and cnt < MAX_MERGE_COUNT and total_chars < TARGET_MERGE_CHARS:
            nxt = tables_out[j]
            nxt_count = table_char_count(nxt)

            if total_chars + nxt_count > TARGET_MERGE_CHARS:
                break

            buf.append(nxt)
            total_chars += nxt_count
            cnt += 1
            j += 1

        if len(buf) == 1:
            merged_all.append(cur)
            i += 1
            continue

        try:
            merged_meta = dict(buf[0].get("meta", {}))
            merged_meta["end_page"] = (
                buf[-1].get("meta", {}).get("end_page", merged_meta.get("end_page"))
            )
            merged_meta["n_rows"] = sum(
                (
                    b.get("meta", {}).get("n_rows", len(b.get("table", []) or []))
                    for b in buf
                )
            )
            merged_meta["n_cols"] = max(
                (
                    b.get("meta", {}).get(
                        "n_cols",
                        max((len(r) for r in (b.get("table", []) or [[]])), default=0),
                    )
                    for b in buf
                ),
                default=0,
            )
            ctx_before = buf[0].get("context_before", "")
            ctx_after = buf[-1].get("context_after", "")
            merged_table = []
            for b in buf:
                rows = b.get("table", []) or []
                merged_table.extend(rows)
            merged_entry = {
                "meta": merged_meta,
                "context_before": ctx_before,
                "context_after": ctx_after,
                "table": merged_table,
            }
            merged_all.append(merged_entry)
        except Exception:
            for b in buf:
                merged_all.append(b)

        i = j

    return merged_all


def merge_key_tables_with_next(
    tables_list: List[Dict[str, Any]], max_merge_count: int = 3
) -> List[Dict[str, Any]]:
    """
    只处理关键词触发的强制合并（无视任何限制）
    不处理普通表格的合并
    """
    if not tables_list:
        return []

    keywords = [
        "前10名股东",
        "前十大股东",
        "前十名股东",
        "前10大股东",
        "前10名无限售条件股东持股情况",
        "股东或前10名股东持股情况",
        "前5名客户",
        "前五名客户",
        "前5大客户",
        "前五大客户",
        "前5名供应商",
        "前五名供应商",
        "前5大供应商",
        "前五大供应商",
        "前十名股东持股情况",
        "前10名股东持股情况",
        "股东持股情况",
        "前五名客户销售额",
        "前五大客户销售额",
        "前五名供应商采购额",
        "前五大供应商采购额",
    ]

    def get_full_chunk_text(table_dict: Dict[str, Any]) -> str:
        """获取完整的区块文本（context_before + 表格内容 + context_after）"""
        parts = []
        if table_dict.get("context_before"):
            parts.append(table_dict["context_before"])

        table_data = table_dict.get("table", [])
        for row in table_data:
            parts.append("\t".join([str(cell) for cell in row]))

        if table_dict.get("context_after"):
            parts.append(table_dict["context_after"])

        return "\n".join(parts)

    def contains_keyword(text: str) -> Tuple[bool, str]:
        if not text:
            return False, ""
        for kw in keywords:
            if kw in text:
                return True, kw
        return False, ""

    merged_tables = []
    i = 0
    total_tables = len(tables_list)

    while i < total_tables:
        current_block = tables_list[i]
        current_text = get_full_chunk_text(current_block)
        is_key, matched_keyword = contains_keyword(current_text)

        if not is_key:
            # 不是关键表格，直接添加（不合并）
            merged_tables.append(current_block)
            i += 1
            continue

        # ===== 是关键表格，强制合并后面 max_merge_count 个表格 =====
        safe_print(f"[关键词强制合并] 检测到关键词: '{matched_keyword}'，强制合并后续{max_merge_count}个表格")

        # 收集要合并的表格
        merged_table_data = []
        merged_context_before_list = []
        merged_context_after_list = []
        merged_meta = dict(current_block.get("meta", {}))
        merged_start_page = merged_meta.get("start_page", 0)
        merged_end_page = merged_meta.get("end_page", merged_start_page)

        # 辅助函数：合并单个表格
        def merge_into_block(table_dict):
            nonlocal merged_end_page
            # 合并表格数据
            for row in table_dict.get("table", []):
                merged_table_data.append(list(row))
            # 更新页码
            next_end_page = table_dict.get("meta", {}).get("end_page", 0)
            if next_end_page:
                merged_end_page = next_end_page
            # 收集前文
            if table_dict.get("context_before"):
                merged_context_before_list.append(table_dict["context_before"])
            # 收集后文
            if table_dict.get("context_after"):
                merged_context_after_list.append(table_dict["context_after"])

        # 合并当前表格
        merge_into_block(current_block)

        # 强制合并后面 max_merge_count 个表格
        j = i + 1
        forced_merge_count = 0
        while j < total_tables and forced_merge_count < max_merge_count:
            next_table = tables_list[j]
            merge_into_block(next_table)
            forced_merge_count += 1
            j += 1

        # 合并所有前文和后文
        merged_context_before = (
            "\n\n".join(merged_context_before_list)
            if merged_context_before_list
            else ""
        )
        merged_context_after = (
            "\n\n".join(merged_context_after_list) if merged_context_after_list else ""
        )

        # 更新元数据
        merged_meta["n_rows"] = len(merged_table_data)
        if merged_table_data:
            merged_meta["n_cols"] = max(len(row) for row in merged_table_data)
        merged_meta["start_page"] = merged_start_page
        merged_meta["end_page"] = merged_end_page
        merged_meta["merged_count"] = forced_merge_count + 1

        # 构建合并后的表格
        merged_entry = {
            "meta": merged_meta,
            "context_before": merged_context_before,
            "context_after": merged_context_after,
            "table": merged_table_data,
        }

        merged_tables.append(merged_entry)
        safe_print(f"[关键词强制合并完成] 共合并 {forced_merge_count + 1} 个表格")

        # 跳过已合并的表格
        i = j

    return merged_tables


def process_pdf_with_pdfplumber(pdf_path: str) -> Dict[str, Any]:
    raw_tables_list = []
    all_pages_clean_lines = {}
    try:
        with safe_pdfplumber_open(pdf_path) as pdf:
            for pnum, page in enumerate(pdf.pages, start=1):
                if is_exit_signaled():
                    return {
                        "extraction_failed": True,
                        "extraction_reason": "USER_INTERRUPT",
                    }
                table_settings = {
                    "vertical_strategy": "lines",
                    "horizontal_strategy": "lines",
                    "intersection_tolerance": 5,
                }
                found_tables = page.find_tables(table_settings=table_settings)
                page_table_bboxes = []
                for t in found_tables:
                    if t.bbox:
                        expanded_bbox = (
                            t.bbox[0] - 1.0,
                            t.bbox[1] - 1.0,
                            t.bbox[2] + 1.0,
                            t.bbox[3] + 1.0,
                        )
                        page_table_bboxes.append(expanded_bbox)
                        df_raw = pd.DataFrame(t.extract())
                        if not df_raw.empty:
                            mat = df_raw.fillna("").astype(str).values.tolist()
                            cleaned_mat = clean_table_matrix(mat)
                            if cleaned_mat:
                                raw_tables_list.append(
                                    {
                                        "page": pnum,
                                        "bbox": t.bbox,
                                        "table": cleaned_mat,
                                        "method": "pdfplumber_lattice_hard_split",
                                    }
                                )

                def not_in_table_zone(obj):
                    if obj.get("object_type") != "char":
                        return True
                    x_mid = (obj["x0"] + obj["x1"]) / 2
                    y_mid = (obj["top"] + obj["bottom"]) / 2
                    for tb in page_table_bboxes:
                        if (tb[0] <= x_mid <= tb[2]) and (tb[1] <= y_mid <= tb[3]):
                            return False
                    return True

                clean_page = page.filter(not_in_table_zone)
                pure_text = clean_page.extract_text(x_tolerance=2, y_tolerance=2) or ""
                current_page_lines = [
                    ln.strip() for ln in pure_text.splitlines() if len(ln.strip()) > 1
                ]
                all_pages_clean_lines[pnum] = current_page_lines
    except Exception as e:
        if is_exit_signaled():
            return {"extraction_failed": True, "extraction_reason": "USER_INTERRUPT"}
        return {"extraction_failed": True, "extraction_reason": str(e)}
    tables_out = []
    full_document_flow = []
    page_start_indices = {}
    line_page = []
    current_idx = 0
    for p in sorted(all_pages_clean_lines.keys()):
        page_start_indices[p] = current_idx
        for line in all_pages_clean_lines[p]:
            full_document_flow.append(line)
            line_page.append(p)
            current_idx += 1
    for tidx, rt in enumerate(raw_tables_list, start=1):
        p = rt["page"]
        this_page_start = page_start_indices.get(p, 0)
        before_start = max(0, this_page_start - CONTEXT_LINES_BEFORE)
        before_context = full_document_flow[before_start:this_page_start]
        after_context = full_document_flow[
            this_page_start : this_page_start + CONTEXT_LINES_AFTER
        ]
        tables_out.append(
            {
                "meta": {
                    "table_id": tidx,
                    "start_page": p,
                    "end_page": p,
                    "bboxes": [rt["bbox"]],
                    "n_rows": len(rt["table"]),
                    "method": rt["method"],
                },
                "context_before": "\n".join(before_context),
                "context_after": "\n".join(after_context),
                "table": rt["table"],
            }
        )
    tables_out = merge_small_tables_same_page(tables_out)

    tables_out = merge_small_tables_across_pages(tables_out)

    # 关键词表格额外合并紧随其后的一个表格。
    tables_out = merge_key_tables_with_next(tables_out, max_merge_count=1)

    return {
        "tables": tables_out,
        "doc_text": "\n".join(full_document_flow),
        "line_page": line_page,
        "pages": sorted(all_pages_clean_lines.keys()),
    }
