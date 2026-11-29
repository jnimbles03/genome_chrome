#!/bin/bash
# Fails until CSV cells that start with a formula prefix are neutralized.
set -euo pipefail
cd "$(dirname "$0")/../.."
export PYTHONPATH="${PWD}/form-genome-structured-cloudrun${PYTHONPATH:+:$PYTHONPATH}"
python3 tests/csv_formula_injection/test_analysis_passthrough.py
node tests/csv_formula_injection/csv_export.test.js /tmp/form-genome-csv-formula.json
