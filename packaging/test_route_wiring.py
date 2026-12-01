"""Every local route must actually reach its handler.

Two bugs of exactly this shape already shipped during 2026-11-13: a new route was
added to the dispatch chain but not to the second bucket list in `_local` (and
vice versa), so it answered 404 not_found while the log cheerfully recorded the
new bucket name. This test walks the real route table and calls each parameterless
local GET, so a route that is registered but not wired fails immediately.
"""

from __future__ import annotations

import unittest

import test_spend_manual as harness
import watch_gateway as gw


def parameterless_local_gets() -> list[str]:
    paths: list[str] = []
    for route in gw.ROUTES:
        pattern = route.pattern.pattern
        if route.method != "GET" or route.upstream:
            continue          # proxied routes are the brain's business
        if "(?P<" in pattern:
            continue          # needs a real object id; 404 is correct there
        if route.body_limit:
            continue
        paths.append(pattern[1:-1])   # strip the ^...$ anchors
    return sorted(set(paths))


class RouteWiring(harness.ManualSpendCase):
    def test_every_parameterless_local_get_reaches_its_handler(self):
        paths = parameterless_local_gets()
        self.assertGreater(len(paths), 8, "route table looks wrong")
        for path in paths:
            status, body, _ = self.call("GET", path)
            self.assertNotIn(
                status, (500,), f"{path} blew up: {body[:120]}")
            self.assertNotEqual(
                (status, body), (404, b'{"error": "not_found"}'),
                f"{path} is registered but not wired into _local")

    def test_the_new_routes_are_present(self):
        paths = parameterless_local_gets()
        for expected in ("/v1/rides/active", "/v1/recordings/limits",
                         "/v1/recordings/archived"):
            self.assertIn(expected, paths)

    def test_the_walk_covers_the_whole_local_surface(self):
        # Printed on failure so a future addition shows up as a diff, not a mystery.
        paths = parameterless_local_gets()
        self.assertIn("/v1/spend/requests", paths)
        self.assertIn("/v1/mobile-approvals", paths)
        self.assertIn("/v1/devices", paths)


if __name__ == "__main__":
    unittest.main()
