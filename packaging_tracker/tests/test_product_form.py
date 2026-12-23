import shutil
import subprocess
import unittest
from pathlib import Path


class ProductFormTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_forecast_details_show_inputs_and_missing_data(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/forecast_details_regression.js'], cwd=root, check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_delivery_retry_and_double_submit(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/delivery_retry_regression.js'], cwd=root, check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_backup_status_is_visible_and_reports_failures(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/backup_status_regression.js'], cwd=root, check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_import_confirmation_uses_current_preview(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/import_consistency_regression.js'], cwd=root, check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_import_issue_csv_neutralizes_spreadsheet_formulas(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/csv_safety_regression.js'], cwd=root, check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_plan_preview_uses_last_date_and_warns_when_old(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/plan_date_regression.js'], cwd=root, check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_processing_suggestions_require_explicit_confirmation(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/processing_suggestions_regression.js'], cwd=root, check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_dashboard_searches_product_sku_and_combines_filters(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/dashboard_search_regression.js'], cwd=root, check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_add_product_form_loads_unassigned_products(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/product_form_regression.js'], cwd=root, check=True, capture_output=True, text=True)
