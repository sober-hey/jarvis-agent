from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_product_cli_and_kernel_package_share_jarvis_name() -> None:
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = "packaging:src:."
    code = (
        "from pathlib import Path; import jarvis; "
        "assert jarvis.PROJECT == Path.cwd(); "
        "from jarvis import PROJECT; "
        "from jarvis.spine import Store; "
        "from jarvis import k1_self_review"
    )
    subprocess.run([sys.executable, "-c", code], cwd=root, env=env, check=True)
