"""Bridge the Node regression test for option-mark confidence into pytest."""

from pathlib import Path


def test_option_mark_confidence_js():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        import pytest

        pytest.skip("node not available")
    script = Path(__file__).parent / "js" / "test_option_mark_confidence.js"
    result = subprocess.run([node, str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_option_confidence_fields_are_published_by_bots():
    """The dashboard can only show confidence if the bots actually send it.

    Guards against a future refactor dropping the new field from the Firestore
    write path while the UI still silently falls back to the old basis label.
    """
    import re

    root = Path(__file__).parent
    js = (root.parent / "static" / "js" / "bot_focus.js").read_text(encoding="utf-8")
    assert "getOptionMarkConfidence" in js
    assert "optionPnlConfidence" in js
    assert re.search(r"pnlConfidenceTag", js)

    # The bots repo is a sibling checkout; when present, assert the field is
    # still written to Firestore. Keep this tolerant of a checkout layout where
    # only the dashboard repo is available.
    bots = root.parent.parent / "tradingbot-bots" / "trading" / "dashboard.py"
    if bots.exists():
        source = bots.read_text(encoding="utf-8")
        assert 'bucket_data["optionPnlConfidence"]' in source
