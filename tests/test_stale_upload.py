"""A failed upload that the user already replaced must not clear the new file."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
@pytest.mark.parametrize(("script", "name_selector"), [("pages.js", "#pages-file-name"), ("sign.js", "#sign-file-name")])
def test_an_old_upload_error_leaves_the_new_file_alone(script, name_selector):
    result = subprocess.run(
        ["node", str(ROOT / "tests" / "js" / "stale_upload.js"), str(ROOT / "static" / script), name_selector],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )

    assert json.loads(result.stdout) == {
        "selected": "nuevo.pdf",
        "label": "nuevo.pdf",
        "status": "Subiendo el documento...",
        "documentId": "abc",
    }
