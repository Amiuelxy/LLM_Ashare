"""从文件名、CSMAR 和年报释义确定主体公司代称。"""

from functools import lru_cache
from pathlib import Path
import re
import traceback
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from .config import SUBJECT_MASK_LABEL
from .runtime import safe_print


def extract_company_info(filename):
    patterns = [
        r"^(\d{6})_([^_]+)_(\d{4})\.(txt|pdf)$",
        r"^(\d{6})_([^_]+)\.(txt|pdf)$",
        r"^(\d+)_(.+?)_(\d{4})\.(txt|pdf)$",
        r"^(\d+)_(.+?)\.(txt|pdf)$",
        r"^extracted_(\d+)_(.+?)\.(txt|pdf)$",
    ]
    for pattern in patterns:
        match = re.search(pattern, filename)
        if match:
            if len(match.groups()) >= 3 and re.fullmatch(
                r"\d{4}", match.group(3) or ""
            ):
                stock_code = match.group(1)
                company_name = match.group(2).strip()
                file_year = match.group(3)
            else:
                stock_code = match.group(1)
                company_name = match.group(2).strip()
                file_year = None
            return company_name, stock_code, file_year
    return None, None, None


@lru_cache(maxsize=1)
def load_csmar_df(excel_path: Path | None) -> pd.DataFrame | None:
    if excel_path is None:
        return None
    try:
        df = pd.read_excel(excel_path, dtype=str)
        df.columns = [column.strip() for column in df.columns]
        df["EndYear"] = (
            df["EndDate"].apply(_extract_year) if "EndDate" in df.columns else None
        )
        return df
    except Exception as error:
        safe_print(f"[CSMAR] 读取失败: {error}")
        return None


def _extract_year(value) -> int | None:
    if pd.isna(value):
        return None
    match = re.search(r"(\d{4})", str(value).strip())
    return int(match.group(1)) if match else None


def get_shortname_from_csmar(
    stock_code: str, file_year: Optional[str], excel_path: Path | None = None
) -> Optional[str]:
    try:
        df = load_csmar_df(excel_path)
        if df is None or "Symbol" not in df.columns or "ShortName" not in df.columns:
            return None
        stock_code = (stock_code or "").strip()
        if not stock_code:
            return None
        cand = df[df["Symbol"] == stock_code]
        if cand.empty:
            try:
                cand = df[
                    df["Symbol"].apply(lambda x: str(x).zfill(6) if pd.notna(x) else x)
                    == str(stock_code).zfill(6)
                ]
            except Exception:
                pass
        if cand.empty:
            return None
        if file_year:
            try:
                year_int = int(str(file_year)[:4])
                cand_year = cand[
                    cand.get("EndYear").notnull() & (cand["EndYear"] == year_int)
                ]
                if not cand_year.empty:
                    return str(cand_year.iloc[0]["ShortName"]).strip()
            except Exception:
                pass
        if "EndYear" in cand.columns:
            try:
                cand2 = cand[cand["EndYear"].notnull()]
                if not cand2.empty:
                    row = cand2.sort_values("EndYear", ascending=False).iloc[0]
                    return str(row["ShortName"]).strip()
            except Exception:
                pass
        try:
            return str(cand.iloc[0]["ShortName"]).strip()
        except Exception:
            return None
    except Exception:
        return None


def mask_subject_company_only(
    content: str,
    tables: List[Dict[str, Any]],
    company_name: str,
    stock_code: str,
    file_year: Optional[str],
    mask_label: str = SUBJECT_MASK_LABEL,
    *,
    excel_path: Path | None = None,
) -> Tuple[str, List[Dict[str, Any]], Dict[str, str]]:
    try:
        to_replace = set()
        if company_name:
            to_replace.add(company_name.strip())
            safe_print(f"[第一次掩码] 添加全称: {company_name.strip()}")
        csmar_short = get_shortname_from_csmar(stock_code, file_year, excel_path)
        if csmar_short:
            to_replace.add(csmar_short.strip())
            safe_print(f"[第一次掩码] 添加CSMAR简称: {csmar_short.strip()}")
        specific_pronouns = ["本公司", "本集团", "本行", "我公司", "本公司及其子公司", "本公司及其附属公司"]
        for p in specific_pronouns:
            to_replace.add(p)
        sorted_keys = sorted(
            [k for k in to_replace if k and len(k) > 1 and k != "公司"],
            key=len,
            reverse=True,
        )
        if not sorted_keys:
            safe_print(f"[第一次掩码] 没有需要替换的词")
            return content, tables, {}
        safe_print(f"[第一次掩码] 待替换词: {sorted_keys}")
        masked_content = content or ""
        for k in sorted_keys:
            masked_content = masked_content.replace(k, mask_label)
        masked_tables = []
        for t in tables or []:
            t_copy = dict(t)
            if "table" in t_copy and t_copy["table"]:
                new_mat = []
                for row in t_copy["table"]:
                    row_processed = []
                    for cell in row:
                        cell_str = str(cell or "")
                        for k in sorted_keys:
                            cell_str = cell_str.replace(k, mask_label)
                        row_processed.append(cell_str)
                    new_mat.append(row_processed)
                t_copy["table"] = new_mat
            if t_copy.get("context_before"):
                ctx_b = t_copy["context_before"]
                for k in sorted_keys:
                    ctx_b = ctx_b.replace(k, mask_label)
                t_copy["context_before"] = ctx_b
            if t_copy.get("context_after"):
                ctx_a = t_copy["context_after"]
                for k in sorted_keys:
                    ctx_a = ctx_a.replace(k, mask_label)
                t_copy["context_after"] = ctx_a
            masked_tables.append(t_copy)
        mask_mapping = {k: mask_label for k in sorted_keys}
        safe_print(f"[第一次掩码] 完成替换，映射关系: {mask_mapping}")
        return masked_content, masked_tables, mask_mapping
    except Exception as e:
        safe_print(f"[mask_subject] 异常: {e}")
        traceback.print_exc()
        return content, tables, {}


def extract_glossary_terms(text: str) -> List[str]:
    """
    从年报文本中定位“释义”章节，提取指代本公司的额外代称（如“本企业”、“本社”等）。
    返回需要替换的术语列表。
    """
    if not text:
        return []
    terms = set()
    glossary_headers = [
        r"释义",
        r"术语解释",
        r"定义",
        r"释\x20*义",
        r"术语\x20*定义",
        r"释意",
    ]
    lines = text.splitlines()
    in_glossary = False
    glossary_content = []
    for line in lines:
        if not in_glossary:
            for header in glossary_headers:
                if re.search(header, line, re.IGNORECASE):
                    in_glossary = True
                    break
        if in_glossary:
            # 遇到下一个章节标题则退出
            if re.match(r"^第[一二三四五六七八九十]+[章节条]", line) or re.match(
                r"^[一二三四五六七八九十]+[、．.]", line
            ):
                break
            glossary_content.append(line.strip())
    glossary_text = " ".join(glossary_content)
    patterns = [
        r"([^，,、\s]{2,})[，,]\s*指",
        r"([^，,、\s]{2,})\s+指",
        r'以下简称\s*[“”""]?([^“”""\s]{2,})[“”""]?',
        r'称\s*[为:：]\s*[“”""]?([^“”""\s]{2,})[“”""]?',
    ]
    for pat in patterns:
        matches = re.findall(pat, glossary_text)
        for m in matches:
            term = m.strip()
            if len(term) > 1 and "公司" not in term and term not in ["上述", "以下", "本报告"]:
                terms.add(term)
    return list(terms)


def mask_glossary_aliases(
    doc_text: str,
    masked_content: str,
    masked_tables: list[dict],
    mask_mapping: dict[str, str],
) -> str:
    """用原始正文识别代称，并更新已掩码的表格和映射。"""
    for term in extract_glossary_terms(doc_text):
        if term in mask_mapping:
            continue
        mask_mapping[term] = SUBJECT_MASK_LABEL
        masked_content = masked_content.replace(term, SUBJECT_MASK_LABEL)
        for table in masked_tables:
            for row in table.get("table", []):
                for index, cell in enumerate(row):
                    row[index] = cell.replace(term, SUBJECT_MASK_LABEL)
            for context_key in ("context_before", "context_after"):
                if table.get(context_key):
                    table[context_key] = table[context_key].replace(
                        term, SUBJECT_MASK_LABEL
                    )
    return masked_content


def apply_mask_to_chunk(
    chunk_text: str, mask_mapping: Dict[str, str], mask_label: str
) -> str:
    """
    对单个chunk进行最终掩码检查，替换映射中遗漏的词。
    """
    if not chunk_text or not mask_mapping:
        return chunk_text
    sorted_terms = sorted(mask_mapping.keys(), key=len, reverse=True)
    for term in sorted_terms:
        if term in chunk_text:
            chunk_text = chunk_text.replace(term, mask_label)
            safe_print(f"[第四次掩码] 在chunk中替换遗漏词: {term} -> {mask_label}")
    return chunk_text
