"""Checks the PDF/A tool's output with veraPDF (https://verapdf.org).

The validator is, in this order:
- the `verapdf` command, if it is on the PATH;
- the Docker image named in VERAPDF_IMAGE (what CI does).

Without either, the validation is skipped. With PDFA_SAMPLES_DIR set, every
converted file is also saved there, as <flavour>/<input>.pdf, to be validated
outside the test run (for instance when the tests run inside a container).
"""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

import app.external_tools as external_tools
from pdfa_samples import SAMPLES

pytestmark = pytest.mark.skipif(
    external_tools.find_ghostscript() is None or external_tools.find_srgb_profile() is None,
    reason="Ghostscript (with its sRGB profile) is not installed",
)


def verapdf_command() -> list[str] | None:
    """The command that validates the PDF given on standard input."""
    if shutil.which("verapdf"):
        return [shutil.which("verapdf")]
    image = os.environ.get("VERAPDF_IMAGE")
    if image:
        # --pull never: the image is downloaded by whoever sets the variable.
        return ["docker", "run", "--rm", "-i", "--network", "none", "--pull", "never", image]
    return None


def failed_rules(pdf: bytes, flavour: str) -> list[str]:
    """The rules of `flavour` that `pdf` breaks, as "clause-test: description"."""
    result = subprocess.run(
        [*verapdf_command(), "--flavour", flavour, "--format", "json"], input=pdf, capture_output=True, timeout=180,
    )
    try:
        validation = json.loads(result.stdout)["report"]["jobs"][0]["validationResult"]
        # A list in current versions, a single object in older ones.
        validation = validation[0] if isinstance(validation, list) else validation
        compliant = validation["compliant"]
        rules = [f"{rule['clause']}-{rule['testNumber']}: {rule['description']}" for rule in validation["details"]["ruleSummaries"]]
    except (ValueError, KeyError, IndexError, TypeError):
        pytest.fail(f"veraPDF gave no report (exit {result.returncode}): {result.stderr.decode(errors='replace')[-2000:]}")
    return rules if not compliant else []


@pytest.mark.parametrize("sample", SAMPLES)
@pytest.mark.parametrize("part", ["1", "2", "3"])
def test_pdfa_output_passes_verapdf(client, part, sample):
    response = client.post("/api/pdfa", files={"file": ("informe.pdf", SAMPLES[sample]())}, data={"part": part})
    assert response.status_code == 200
    flavour = f"{part}b"

    samples_dir = os.environ.get("PDFA_SAMPLES_DIR")
    if samples_dir:
        saved = Path(samples_dir) / flavour / f"{sample}.pdf"
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(response.content)
    if verapdf_command() is None:
        pytest.skip("veraPDF is not available (no `verapdf` command and no VERAPDF_IMAGE)")

    assert failed_rules(response.content, flavour) == []
