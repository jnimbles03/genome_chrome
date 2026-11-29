"""Formula injection from an analyzed PDF into extension CSV exports.

The upload route under test is the product's /api/analyze/upload handler.
The CSV checks load the extension scripts and run the popup store path and
the My Dashboard export path. They fail while those writers leave a cell
whose parsed text starts with a spreadsheet formula prefix.

Run:
  python3 -m unittest tests.test_csv_formula_injection
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / "tests" / "build_formula_analysis_response.py"
CHECK = ROOT / "tests" / "csv_formula_injection.test.js"


class CsvFormulaInjectionTest(unittest.TestCase):
    def test_analyzed_pdf_formula_is_neutralized_in_csv_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload_path = Path(tmp) / "analysis_response.json"
            built = subprocess.run(
                [sys.executable, str(BUILDER), str(payload_path)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                built.returncode,
                0,
                built.stdout + built.stderr,
            )
            payload = json.loads(payload_path.read_text())
            self.assertTrue(payload["http_body"]["results"]["title"].startswith("="))
            self.assertNotIn("ok", payload["http_body"]["results"])

            checked = subprocess.run(
                ["node", str(CHECK), str(payload_path)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            output = checked.stdout + checked.stderr
            self.assertEqual(checked.returncode, 0, output)


if __name__ == "__main__":
    unittest.main()
