"""写入原有格式的 chunk JSONL 和断点续跑记录。"""

from datetime import datetime
import json
import os
from pathlib import Path
import random
import tempfile
import time

from .chunks import Chunk, is_table_chunk_text
from .runtime import safe_print


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {"processed": {}, "skipped": {}, "deferred": {}, "version": 1}


def save_state(path: Path, state: dict):
    state["updated_at"] = datetime.now().isoformat()
    for attempt in range(10):
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as stream:
                tmp_path = Path(stream.name)
                json.dump(state, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            tmp_path.replace(path)
            return
        except OSError:
            if attempt == 9:
                raise
            time.sleep(random.uniform(0.1, 0.5))
        finally:
            if tmp_path:
                tmp_path.unlink(missing_ok=True)


def append_jsonl(path: Path, record: dict):
    record = {**record, "timestamp": datetime.now().isoformat()}
    try:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as error:
        safe_print(f"[append_jsonl] 写入失败 {path}: {error}")


def save_chunks_to_jsonl(
    filename: str,
    company_name: str,
    stock_code: str,
    file_year: str | None,
    chunks: list[Chunk],
    mask_mapping: dict[str, str],
    output_dir: Path,
) -> Path:
    output_path = output_dir / f"{Path(filename).stem}_chunks.jsonl"
    total = len(chunks)
    meta = {
        "source_file": filename,
        "company_name": company_name,
        "stock_code": stock_code,
        "file_year": file_year,
        "generated_at": datetime.now().isoformat(),
        "total_chunks": total,
        "mask_mapping": mask_mapping,
    }
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output_dir, delete=False
        ) as stream:
            tmp_path = Path(stream.name)
            stream.write(json.dumps({"__meta__": meta}, ensure_ascii=False) + "\n")
            for index, chunk in enumerate(chunks, start=1):
                has_table_markers = (
                    "--- TABLE_TSV_BEGIN ---" in chunk.content
                    and "--- TABLE_TSV_END ---" in chunk.content
                )
                record = {
                    "chunk_id": f"{index}/{total}",
                    "chunk_hash": chunk.content_hash,
                    "type": "table"
                    if has_table_markers or is_table_chunk_text(chunk.content)
                    else "text",
                    "section": chunk.section,
                    "content": chunk.content.strip(),
                }
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        tmp_path.replace(output_path)
    finally:
        if tmp_path:
            tmp_path.unlink(missing_ok=True)
    return output_path
