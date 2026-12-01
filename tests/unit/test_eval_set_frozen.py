"""S0.5.2 评测集冻结校验：哈希、保留集权限、开发/保留集不相交。"""

import hashlib
import json
import os
from pathlib import Path

E = Path(__file__).resolve().parents[2] / "evaluation" / "timeline-session"


def _sums():
    out = {}
    for line in (E / "SHA256SUMS").read_text().splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            out[Path(name.strip()).name] = digest
    return out


def test_hash_matches():
    sums = _sums()
    for name in ("raw.jsonl", "labeled.jsonl"):
        assert hashlib.sha256((E / name).read_bytes()).hexdigest() == sums[name], name


def test_reserve_permissions():
    assert os.stat(E / "reserve.jsonl").st_mode & 0o777 == 0o600
    assert os.stat(E).st_mode & 0o777 == 0o700


def test_dev_and_reserve_disjoint():
    def ids(n):
        return {
            json.loads(line)["msg_id"] for line in (E / n).read_text().splitlines() if line.strip()
        }

    dev, res, lab = ids("dev.jsonl"), ids("reserve.jsonl"), ids("labeled.jsonl")
    assert not dev & res
    assert dev | res == lab


def test_labels_well_formed():
    keys = {
        "msg_id",
        "belongs_to",
        "is_new",
        "is_direction_change",
        "has_decision",
        "has_commitment",
        "has_risk",
    }
    rows = [
        json.loads(line) for line in (E / "labeled.jsonl").read_text().splitlines() if line.strip()
    ]
    assert rows and all(keys <= set(r) for r in rows)
    first = {}
    for r in sorted(rows, key=lambda r: r["timestamp"]):
        assert r["is_new"] == (r["belongs_to"] not in first), r["msg_id"]
        first.setdefault(r["belongs_to"], r["msg_id"])
