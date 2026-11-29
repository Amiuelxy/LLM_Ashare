"""正文清洗，以及年报章节和目录的识别。"""

import re
from typing import Any, Dict, List, Optional, Tuple

from .config import SUBJECT_MASK_LABEL


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def clean_repetitive_headers_footers(text: str, mask_label: str, file_year: str) -> str:
    if not text:
        return ""
    report_pattern = (
        rf"{re.escape(mask_label)}\s*{re.escape(str(file_year))}\s*(?:年\s*)?年度报告"
    )
    page_patterns = [
        r"第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?",
        r"P(?:age)?\s*\d+",
        r"\d+\s*/\s*\d+",
    ]
    cleaned_text = text
    cleaned_text = re.sub(report_pattern, "", cleaned_text, flags=re.IGNORECASE)
    for p in page_patterns:
        cleaned_text = re.sub(p, "", cleaned_text)
    cleaned_text = re.sub(r"\n{3,}", "\n\n", cleaned_text)
    return cleaned_text.strip()


def clean_chunk_for_llm(chunk: str, mask_label: str = SUBJECT_MASK_LABEL) -> str:
    """
    清洗 chunk 内容：
     - 删除年报标题/掩码+年/表格标记等噪音
     - 把 tabs -> space，压缩多余空格（保留列间空格）
     - 合并被拆开的中文/数字
    """
    if not chunk:
        return ""

    chunk = chunk.replace("\r\n", "\n").replace("\r", "\n")

    year_variants = [r"2024", r"二零二四", r"二〇二四", r"二Ｏ二四", r"二o二四", r"二0二4"]
    year_pat = "(" + "|".join(year_variants) + ")"

    patterns_to_remove = [
        rf"{re.escape(mask_label)}\s*{year_pat}\s*年?\s*年度\s*报告",
        rf"{re.escape(mask_label)}\s*年\s*度\s*报告",
        r"年\s*度\s*报\s*告",
        r"年\s*度\s*报\s*告\s*全\s*文",
        r"【表格后文】[:：]?\s*",
        r"【表格前文】[:：]?\s*",
        r"【表格内容】[:：]?\s*",
        r"【正文开始】[:：]?\s*",
        r"【正文结束】[:：]?\s*",
    ]
    for pat in patterns_to_remove:
        chunk = re.sub(pat, "", chunk, flags=re.IGNORECASE)

    chunk = chunk.replace("\t", " ")

    cleaned_lines = []
    for line in chunk.split("\n"):
        line = line.strip()
        if not line:
            continue
        line = re.sub(r"[ \u3000]+", " ", line)
        while re.search(r"([\u4e00-\u9fff])\s+([\u4e00-\u9fff])", line):
            line = re.sub(r"([\u4e00-\u9fff])\s+([\u4e00-\u9fff])", r"\1\2", line)
        while re.search(r"(\d)\s+(\d)", line):
            line = re.sub(r"(\d)\s+(\d)", r"\1\2", line)
        line = re.sub(r"\s+([，,。；：、\)\]）】])", r"\1", line)
        line = re.sub(r"([（\[\(【])\s+", r"\1", line)
        cleaned_lines.append(line)

    cleaned = "\n".join(cleaned_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# 是否像目录条目（TOC）的单行判断
def _looks_like_toc_line(s: str) -> bool:
    if not s:
        return False
    s = s.strip()
    # 明确目录标题行
    if re.match(r"^(目\s*录|目录)$", s):
        return True
    # 常见目录条目：文本 + 多个点 + 页码（例如 "第一节 释义 ........ 2"）
    if re.search(r"\.{2,}\s*\d+\s*$", s):
        return True
    # 或者双空格/多空格 + 页码，且行不长（避免误判正文）
    if re.search(r"\s{2,}\d+\s*$", s) and len(s) < 220:
        return True
    # 也匹配形如 "第一节 释义 2" 的形式（文本包含第X节并以页码结尾）
    if re.search(r"第[一二三四五六七八九十0-9]+[章节节]?.*\d+\s*$", s) and len(s) < 220:
        return True
    return False


# 标题是否可信（不把 TOC 行/很长行/以句号结尾的句子当标题）
def _is_trustworthy_heading(s: str) -> bool:
    if not s:
        return False
    if _looks_like_toc_line(s):
        return False
    s_strip = s.strip()
    if s_strip.endswith("。") or s_strip.endswith("！") or s_strip.endswith("?"):
        return False
    if len(s_strip) > 200:
        return False
    return True


# 解析 TOC block 中可能的条目，返回 list of (title, page_int)
def _parse_toc_entries(block_lines: List[str]) -> List[Tuple[str, int]]:
    entries = []
    for ln in block_lines:
        s = ln.strip()
        if not s:
            continue
        # 常见模式1: "某某章节 …… 123" （dots）
        m = re.search(r"^(?P<title>.+?)\s*\.{2,}\s*(?P<page>\d{1,4})\s*$", s)
        if m:
            t = m.group("title").strip()
            p = int(m.group("page"))
            entries.append((t, p))
            continue
        # 模式2: "某某章节    123" （多个空格）
        m = re.search(r"^(?P<title>.+?)\s{2,}(?P<page>\d{1,4})\s*$", s)
        if m:
            t = m.group("title").strip()
            p = int(m.group("page"))
            entries.append((t, p))
            continue
        # 模式3: 行内含 "第X节 名称 123" （宽松匹配）
        m = re.search(r"^(?P<title>.*\D)\s+(?P<page>\d{1,4})\s*$", s)
        if m:
            # 尝试把末尾数字作为页码，但要排除行首就为数字的情况
            t = m.group("title").strip()
            page_str = m.group("page")
            try:
                p = int(page_str)
                # 过滤异常短 title
                if len(t) >= 1 and len(page_str) <= 4:
                    entries.append((t, p))
                    continue
            except:
                pass
        # else 忽略
    return entries


# 把 TOC 中的页码映射到文档的行索引（返回第一个匹配页的行索引或 None）
def _map_page_to_first_line(page_num: int, line_page: List[int]) -> Optional[int]:
    if not line_page:
        return None
    for idx, pg in enumerate(line_page):
        try:
            if int(pg) == int(page_num):
                return idx
        except Exception:
            continue
    # 若没有精确匹配，尝试找最近的页码（最小绝对差）
    best_idx = None
    best_diff = None
    try:
        for idx, pg in enumerate(line_page):
            try:
                diff = abs(int(pg) - int(page_num))
            except:
                continue
            if best_diff is None or diff < best_diff:
                best_diff = diff
                best_idx = idx
    except Exception:
        return None
    return best_idx


# 扩展 TOC block（从 first_toc_line 向上下扩展包含相邻 TOC-like 行）
def _expand_toc_block(start_idx: int, lines: List[str]) -> Tuple[int, int]:
    s = start_idx
    e = start_idx
    # 向上扩展：包含连续的 toc-like 行或少量空行
    while s - 1 >= 0 and (
        _looks_like_toc_line(lines[s - 1]) or lines[s - 1].strip() == ""
    ):
        s -= 1
    # 向下扩展：包含 toc-like 行并允许少量空行间隔 (最多 gap_allow)
    gap_allow = 1
    gap = 0
    for j in range(start_idx, len(lines)):
        if _looks_like_toc_line(lines[j]) or lines[j].strip() == "":
            e = j
            gap = 0
        else:
            gap += 1
            if gap > gap_allow:
                break
            e = j
    return s, e


def split_into_sections(doc_text: str, line_page: List[int]) -> List[Dict[str, Any]]:
    lines = [ln.rstrip() for ln in (doc_text or "").splitlines()]
    if not lines:
        return []

    n = len(lines)

    # 仅匹配“第X章/第X节”
    heading_re = re.compile(r"^\s*第[一二三四五六七八九十百千万0-9]+[章节节]\b.*")

    # 1) 找到所有严格的第X章/第X节标题索引
    heading_idxs = [
        i
        for i, line in enumerate(lines)
        if heading_re.match(line) and _is_trustworthy_heading(line)
    ]

    # 2) 找到可能的 TOC 起点（首个包含 '目录' 或看起来像 TOC 的行）
    toc_first = None
    for i, ln in enumerate(lines):
        if re.search(r"目\s*录|^目录$", ln) or _looks_like_toc_line(ln):
            toc_first = i
            break

    toc_start = toc_end = None
    parsed_toc_entries = []
    if toc_first is not None:
        toc_start, toc_end = _expand_toc_block(toc_first, lines)
        # 解析条目（用于映射页码到行号，增强章节边界）
        toc_block_lines = (
            lines[toc_start : toc_end + 1]
            if toc_start is not None and toc_end is not None
            else []
        )
        parsed_toc_entries = _parse_toc_entries(toc_block_lines)

    sections = []
    used = [False] * n

    # 仅当目录完整出现在首个章节之前，才单独保留为一节。
    if toc_start is not None and heading_idxs:
        first_heading = heading_idxs[0]

        if toc_end < first_heading:
            title_raw = lines[toc_start].strip()
            title = title_raw
            start_page = (
                line_page[toc_start]
                if toc_start < len(line_page)
                else (line_page[0] if line_page else 1)
            )
            end_page = (
                line_page[toc_end]
                if toc_end < len(line_page)
                else (line_page[-1] if line_page else start_page)
            )
            sections.append(
                {
                    "title_raw": title_raw,
                    "title": title,
                    "start_line": toc_start,
                    "end_line": toc_end,
                    "start_page": start_page,
                    "end_page": end_page,
                    "text": "\n".join(lines[toc_start : toc_end + 1]),
                    "parsed_toc_entries": parsed_toc_entries,
                }
            )
            for k in range(toc_start, toc_end + 1):
                used[k] = True

    # 3) 基于 heading_idxs 构建以第X章/第X节为起点的 sections
    for idx_pos, start_idx in enumerate(heading_idxs):
        if used[start_idx]:
            continue
        next_heading = idx_pos + 1
        end_idx = (
            heading_idxs[next_heading] - 1
            if next_heading < len(heading_idxs)
            else n - 1
        )

        # 如果区间内全部被 used（例如被 TOC 吞掉），则跳过
        if all(used[k] for k in range(start_idx, end_idx + 1)):
            continue

        title_raw = lines[start_idx].strip()
        title = re.sub(
            r"^\s*第[一二三四五六七八九十百千万0-9]+[章节节]\s*[:：]?\s*", "", title_raw
        ).strip()
        if not title:
            title = title_raw

        # 尝试用 parsed_toc_entries 调整 start_line（如果 TOC 给出的页码能映射到更准确的行）
        adjusted_start_idx = start_idx
        if parsed_toc_entries:
            for t_entry, pg in parsed_toc_entries:
                if title and (
                    title in t_entry or t_entry in title or title.split()[0] in t_entry
                ):
                    mapped = _map_page_to_first_line(pg, line_page)
                    if mapped is not None:
                        # 不接受把 start 往前移，至少不早于 heading 本身
                        mapped = max(mapped, start_idx)
                        if 0 <= mapped <= end_idx:
                            adjusted_start_idx = mapped
                            break

        start_idx_use = adjusted_start_idx
        start_page = (
            line_page[start_idx_use]
            if start_idx_use < len(line_page)
            else (line_page[0] if line_page else 1)
        )
        end_page = (
            line_page[end_idx]
            if end_idx < len(line_page)
            else (line_page[-1] if line_page else start_page)
        )
        sections.append(
            {
                "title_raw": title_raw,
                "title": title,
                "start_line": start_idx_use,
                "end_line": end_idx,
                "start_page": start_page,
                "end_page": end_page,
                "text": "\n".join(lines[start_idx_use : end_idx + 1]),
            }
        )
        for k in range(start_idx_use, end_idx + 1):
            used[k] = True

    # 4) 如果没有识别到任何第X章/节标题（fallback：全文为1个 section）
    if not sections:
        start_line = 0
        end_line = n - 1
        start_page = line_page[0] if line_page else 1
        end_page = line_page[-1] if line_page else 1
        return [
            {
                "title_raw": "",
                "title": "",
                "start_line": start_line,
                "end_line": end_line,
                "start_page": start_page,
                "end_page": end_page,
                "text": "\n".join(lines[start_line : end_line + 1]),
            }
        ]

    # 5) 若文档开头还有未包含的前言（未被 used），插入为第一个无标题 section
    first_section_start = min(s["start_line"] for s in sections)
    if first_section_start > 0:
        pre_lines = [lines[i] for i in range(0, first_section_start) if not used[i]]
        if pre_lines:
            start_page = line_page[0] if line_page else 1
            end_page = (
                line_page[first_section_start - 1]
                if (first_section_start - 1) < len(line_page)
                else start_page
            )
            sections.insert(
                0,
                {
                    "title_raw": "",
                    "title": "",
                    "start_line": 0,
                    "end_line": first_section_start - 1,
                    "start_page": start_page,
                    "end_page": end_page,
                    "text": "\n".join(lines[0:first_section_start]),
                },
            )

    sections = sorted(sections, key=lambda x: x["start_line"])
    return sections


def _is_toc_section(sec: Dict[str, Any]) -> bool:
    title_raw = (sec.get("title_raw") or "").strip()
    if title_raw and ("目录" in title_raw or re.search(r"目\s*录", title_raw)):
        return True
    txt = sec.get("text") or ""
    if re.search(r"\.{2,}\s*\d+\s*$", txt, flags=re.M):
        return True
    if sec.get("parsed_toc_entries"):
        return True
    return False


def merge_toc_sections(sections: list[dict]) -> list[dict]:
    toc_sections = []
    other_sections = []
    for section in sections:
        (toc_sections if _is_toc_section(section) else other_sections).append(section)
    if not toc_sections:
        return other_sections

    first_line = min(section.get("start_line", 0) for section in toc_sections)
    merged = {
        "title_raw": "目录",
        "title": "目录",
        "start_line": first_line,
        "end_line": max(section.get("end_line", 0) for section in toc_sections),
        "start_page": min(section.get("start_page", 0) for section in toc_sections),
        "end_page": max(section.get("end_page", 0) for section in toc_sections),
        "text": "\n\n".join(
            section["text"] for section in toc_sections if section.get("text")
        ).strip(),
        "parsed_toc_entries": [],
    }
    for index, section in enumerate(other_sections):
        if section.get("start_line", 0) > first_line:
            other_sections.insert(index, merged)
            break
    else:
        other_sections.append(merged)
    return other_sections
