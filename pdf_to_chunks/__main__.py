"""命令行入口，使用 python -m pdf_to_chunks 运行。"""

import argparse
from pathlib import Path
import sys

from .config import BatchConfig, MAX_FILE_WORKERS


def main() -> int:
    parser = argparse.ArgumentParser(description="将 A 股年报 PDF 转换为 JSONL chunk。")
    parser.add_argument("--input-dir", type=Path, required=True, help="原始 PDF 所在目录")
    parser.add_argument("--output-dir", type=Path, required=True, help="输出 JSONL 的目录")
    parser.add_argument("--csmar-excel", type=Path, help="可选的 CSMAR 公司简称 .xlsx 文件")
    parser.add_argument(
        "--workers", type=int, default=MAX_FILE_WORKERS, help="最大进程数（默认 %(default)s）"
    )
    args = parser.parse_args()
    if not args.input_dir.is_dir():
        parser.error(f"输入目录不存在或不可访问: {args.input_dir}")
    if args.workers < 1 or (sys.platform == "win32" and args.workers > 61):
        parser.error("--workers 必须为正整数，Windows 最多支持 61 个进程")

    from .pipeline import process_batch

    config = BatchConfig(
        args.input_dir, args.output_dir, args.csmar_excel, args.workers
    )
    try:
        state, interrupted = process_batch(config)
    except OSError as error:
        parser.exit(1, f"批处理失败: {error}\n")
    processed = len(state.get("processed") or {})
    deferred = len(state.get("deferred") or {})
    skipped = len(state.get("skipped") or {})
    print(f"累计记录：已完成 {processed}，待重试 {deferred}，已跳过 {skipped}")
    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
