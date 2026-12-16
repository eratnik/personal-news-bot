import shutil
import subprocess
import unittest
from pathlib import Path


class ProductFormTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for the frontend regression test')
    def test_add_product_form_loads_unassigned_products(self):
        root = Path(__file__).resolve().parents[1]
        subprocess.run(['node', 'tests/product_form_regression.js'], cwd=root, check=True, capture_output=True, text=True)
