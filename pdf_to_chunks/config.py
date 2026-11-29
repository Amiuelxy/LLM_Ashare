"""批处理输入与论文预处理参数。"""

from dataclasses import dataclass
from pathlib import Path

MAX_FILE_WORKERS = 8
SUBJECT_MASK_LABEL = "上市公司Z"
CHUNK_SIZE = 2750
CHUNK_OVERLAP = 150
MIN_CHUNK_SIZE = 100
TARGET_MERGE_CHARS = 2000


@dataclass(frozen=True)
class BatchConfig:
    input_dir: Path
    output_dir: Path
    csmar_excel: Path | None = None
    workers: int = MAX_FILE_WORKERS

    @property
    def progress_file(self) -> Path:
        return self.input_dir / "pdf_to_chunks_progress.json"

    @property
    def failed_files_log(self) -> Path:
        return self.input_dir / "pdf_to_chunks_failed.jsonl"
