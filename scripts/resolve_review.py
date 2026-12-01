#!/usr/bin/env python3
"""Print confirmation mail text for Sir to send from the registered address.

This helper never connects to the daemon, signs a credential, or writes a DB.
Only mail_bridge can supply the single-use mail-ingress proof. Resolution releases
cross-job replay suppression, never retries a job or approves its output.
"""

from __future__ import annotations

import argparse
import re


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_id")
    parser.add_argument("--reason", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", args.job_id):
        parser.error("invalid job_id (never normalized)")
    reason = args.reason.strip()
    if not reason or len(reason) > 1000 or "\n" in reason or "\r" in reason:
        parser.error("--reason must be one nonempty line, at most 1000 characters")
    print(f"解除审查 {args.job_id} {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
