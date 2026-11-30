import csv
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from extract_relations.__main__ import main
from extract_relations.client import IncompleteResponse, QwenClient, extract, parse_relations


ROOT = Path(__file__).resolve().parents[1]
ROW = {
    "Subject": "上市公司Z",
    "Related_company": "乙方示例企业",
    "Type": "战略合作",
    "Evidence": "上市公司Z已与乙方示例企业签署战略合作协议",
    "Current": 1,
    "Substantive": 0,
}


def api_response(rows, reason="stop"):
    return io.StringIO(json.dumps({
        "choices": [{"message": {"content": json.dumps(rows)}, "finish_reason": reason}]
    }))


class ExtractionTest(unittest.TestCase):
    def test_parser_rejects_incomplete_records_and_accepts_empty_array(self):
        self.assertEqual(parse_relations(" [] "), [])
        for invalid in ("", "{}", "[", json.dumps([{**ROW, "Substantive": False}])):
            with self.subTest(invalid=invalid), self.assertRaises(IncompleteResponse):
                parse_relations(invalid)

    @patch("extract_relations.client.time.sleep")
    @patch("extract_relations.client.urlopen")
    def test_rate_limit_retries_the_same_request(self, request, pause):
        related = "上市公司Z科技股份有限公司"
        request.side_effect = [
            HTTPError("https://example.test", 429, "limit", {}, None),
            api_response([{**ROW, "Related_company": related}]),
        ]
        client = QwenClient("test-only", "https://example.test/v1", "qwen-plus", 4096, 10, 1)
        rows = extract(client, "上市公司Z与上市公司Z科技股份有限公司签约。", "text", "2024", "", 2, [])
        self.assertEqual(rows[0]["Subject"], "上市公司Z")
        self.assertEqual(rows[0]["Related_company"], related)
        self.assertEqual(request.call_args_list[0].args[0].data, request.call_args_list[1].args[0].data)
        pause.assert_called_once()

    @patch("extract_relations.client.urlopen")
    def test_cli_retries_only_the_failed_chunk(self, request):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, {"DASHSCOPE_API_KEY": "test-only", "QWEN_MODEL": "", "QWEN_BASE_URL": ""}
        ):
            input_dir = Path(folder) / "inputs"
            input_dir.mkdir()
            shutil.copyfile(ROOT / "examples" / "synthetic_report.jsonl", input_dir / "a.jsonl")
            shutil.copyfile(input_dir / "a.jsonl", input_dir / "z.jsonl")
            output_dir = Path(folder) / "outputs"
            args = [
                "--chunks-dir", str(input_dir), "--output-dir", str(output_dir),
                "--limit-files", "1", "--retries", "0",
            ]
            request.side_effect = [
                api_response([ROW]),
                HTTPError("https://example.test", 429, "limit", {}, None),
            ]
            self.assertEqual(main(args), 1)
            self.assertEqual(request.call_count, 2)
            payload = json.loads(request.call_args_list[0].args[0].data)
            self.assertEqual(payload["model"], "qwen-plus")
            self.assertIn("Substantive", payload["messages"][0]["content"])
            self.assertIn("报告年度：2024", payload["messages"][1]["content"])
            self.assertNotIn("甲方示例企业", payload["messages"][1]["content"])
            failures = (output_dir / "failed_chunks.jsonl").read_text(encoding="utf-8")
            self.assertEqual(json.loads(failures)["origin_chunk"], "2/2")

            request.reset_mock(side_effect=True)
            request.side_effect = [api_response([])]
            self.assertEqual(main(args), 0)
            self.assertEqual(request.call_count, 1)
            self.assertEqual((output_dir / "failed_chunks.jsonl").stat().st_size, 0)
            with (output_dir / "relations.csv").open(encoding="utf-8-sig", newline="") as stream:
                result = list(csv.DictReader(stream))
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["stock_code"], "000001")
            self.assertEqual(result[0]["Current"], "1")
            self.assertEqual(result[0]["Substantive"], "0")

            request.reset_mock(side_effect=True)
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "", "QWEN_API_KEY": ""}):
                self.assertEqual(main(args), 0)
            request.assert_not_called()

    def test_truncated_table_is_split_with_header(self):
        class Client:
            def __init__(self):
                self.data = []

            def complete(self, messages):
                self.data.append(messages[-1]["content"])
                return ("[]", "length" if len(self.data) == 1 else "stop")

        client = Client()
        responses = []
        content = (
            "表格前文\n--- TABLE_TSV_BEGIN ---\n企业名称\t金额\n甲公司\t1\n"
            "乙公司\t2\n--- TABLE_TSV_END ---\n表格后文"
        )
        self.assertEqual(extract(client, content, "table", "2024", "财务报告", 1, responses), [])
        self.assertEqual([row["part"] for row in responses], ["1", "1.1", "1.2"])
        self.assertIn("企业名称\t金额\n甲公司\t1", client.data[1])
        self.assertIn("企业名称\t金额\n乙公司\t2", client.data[2])
        self.assertNotIn("甲公司", client.data[2])


if __name__ == "__main__":
    unittest.main()
