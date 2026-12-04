from pathlib import Path
import subprocess

import pytest


@pytest.mark.qa_gate
@pytest.mark.parametrize("scenario", [
    "off-no-subscription", "server-disabled", "status-error",
    "late-enable-after-off", "late-error-after-off",
    "late-disable-after-enable", "late-error-after-enable",
])
def test_notification_consent_survives_state_refresh(scenario):
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["node", str(root / "tests/node/push_opt_out.cjs"),
         str(root / "app/static/dashboard/app.js"), scenario],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
