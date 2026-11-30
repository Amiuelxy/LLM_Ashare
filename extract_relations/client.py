"""Qwen Chat Completions、响应校验和分块补救。"""

import json
import re
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .prompt import FIELDS, RELATION_TYPES, build_messages


class ExtractionError(Exception):
    """当前分块未完成，可以在后续运行中重试。"""


class ConfigurationError(Exception):
    """API 配置需要修正。"""


class IncompleteResponse(ExtractionError):
    """模型未返回符合约定的完整 JSON 数组。"""


def parse_relations(content: str) -> list[dict]:
    # 兼容模型偶尔返回的完整 Markdown 代码围栏。
    content = content.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.IGNORECASE | re.DOTALL)
    if fence:
        content = fence.group(1)
    try:
        rows = json.loads(content)
    except json.JSONDecodeError as exc:
        raise IncompleteResponse("模型返回了无效 JSON") from exc
    if not isinstance(rows, list):
        raise IncompleteResponse("模型响应须为 JSON 数组")
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(FIELDS):
            raise IncompleteResponse("关系记录须包含附录规定的六个字段")
        if any(not isinstance(row[key], str) or not row[key].strip() for key in FIELDS[:4]):
            raise IncompleteResponse("关系的实体、类型和依据须为非空字符串")
        if row["Type"] not in RELATION_TYPES:
            raise IncompleteResponse("关系类型超出附录二的枚举")
        if any(type(row[key]) is not int or row[key] not in (0, 1) for key in FIELDS[4:]):
            raise IncompleteResponse("Current 和 Substantive 须为整数 0 或 1")
    return rows


def split_content(content: str, kind: str) -> list[str]:
    begin = "--- TABLE_TSV_BEGIN ---"
    end = "--- TABLE_TSV_END ---"
    if kind == "table":
        blocks = re.split(r"(?m)^={8,}[ \t]*$", content)
        blocks = [block.strip() for block in blocks if block.strip()]
        if len(blocks) > 1:
            middle = len(blocks) // 2
            separator = "\n" + "=" * 30 + "\n"
            return [separator.join(blocks[:middle]), separator.join(blocks[middle:])]
        if content.count(begin) == content.count(end) == 1:
            before, _, rest = content.partition(begin)
            table, _, after = rest.partition(end)
            lines = table.strip("\r\n").splitlines()
            if len(lines) < 3:
                return []
            header, *data = lines
            middle = len(data) // 2
            return [
                before + begin + "\n" + "\n".join([header, *part]) + "\n" + end + after
                for part in (data[:middle], data[middle:])
            ]
        lines = content.splitlines()
        if len(lines) < 3:
            return []
        header, *data = lines
        middle = len(data) // 2
        return ["\n".join([header, *part]) for part in (data[:middle], data[middle:])]
    if len(content) < 2:
        return []
    boundaries = [m.end() for m in re.finditer(r"[\n。！？；]", content) if m.end() < len(content)]
    middle = len(content) // 2
    near_middle = [position for position in boundaries if middle / 2 <= position <= middle * 1.5]
    split_at = min(near_middle, key=lambda position: abs(position - middle)) if near_middle else middle
    return [content[:split_at], content[split_at:]]


@dataclass(frozen=True)
class QwenClient:
    api_key: str
    base_url: str
    model: str
    max_tokens: int
    timeout: float
    retries: int

    def complete(self, messages: list[dict]) -> tuple[str, str]:
        if not self.api_key:
            raise ConfigurationError("请设置 DASHSCOPE_API_KEY 或 QWEN_API_KEY")
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        request = Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        for attempt in range(self.retries + 1):
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    result = json.load(response)
                break
            except HTTPError as exc:
                status = exc.code
                exc.close()
                if status in (401, 403, 404):
                    raise ConfigurationError(f"Qwen API 返回 HTTP {status}，请检查密钥、接入地址和模型") from None
                if (status not in (408, 429) and status < 500) or attempt == self.retries:
                    raise ExtractionError(f"Qwen API 返回 HTTP {status}") from None
            except (URLError, OSError):
                if attempt == self.retries:
                    raise ExtractionError("Qwen API 网络错误或超时") from None
            except (ValueError, UnicodeError):
                raise ExtractionError("Qwen API 返回了无效的响应体") from None
            time.sleep(min(2 ** attempt, 30))
        try:
            choice = result["choices"][0]
            content = choice["message"].get("content") or ""
            finish_reason = choice["finish_reason"]
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ExtractionError("Qwen API 响应缺少有效的 choices") from None
        if not isinstance(content, str):
            raise ExtractionError("Qwen API 响应内容不是文本")
        return content, finish_reason


def extract(
    client: QwenClient, content: str, kind: str, year: str, section: str,
    max_split_depth: int, responses: list[dict], part: str = "1", depth: int = 0,
) -> list[dict]:
    raw, reason = client.complete(build_messages(content, year, section))
    responses.append({"part": part, "finish_reason": reason, "response": raw})
    try:
        if reason != "stop":
            if reason == "length":
                raise IncompleteResponse("模型输出达到长度上限")
            raise ExtractionError(f"Qwen 未正常结束生成，finish_reason={reason!r}")
        return parse_relations(raw)
    except IncompleteResponse:
        parts = split_content(content, kind) if depth < max_split_depth else []
        if not parts:
            raise
        rows = []
        for index, piece in enumerate(parts, start=1):
            rows.extend(extract(
                client, piece, kind, year, section, max_split_depth, responses,
                part=f"{part}.{index}", depth=depth + 1,
            ))
        # 重复表头可能使同一行在两个补救分块中出现。
        return [dict(items) for items in dict.fromkeys(tuple(sorted(row.items())) for row in rows)]
