"""dispatch() must treat a configured iMessage channel as reachable (Hermes 2026-10-27)."""
import ast
import pathlib
import unittest

SRC = pathlib.Path(__file__).with_name("daemon_wiring.py").read_text()


def _dispatch_call() -> ast.Call:
    tree = ast.parse(SRC)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "dispatch":
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "dispatch_intents"
                ):
                    return sub
    raise AssertionError("dispatch_intents call not found in Wiring.dispatch")


class ReachableTest(unittest.TestCase):
    def test_online_argument_includes_imessage_availability(self):
        call = _dispatch_call()
        online = [k for k in call.keywords if k.arg == "online"]
        self.assertEqual(len(online), 1)
        func = next(
            n for n in ast.walk(ast.parse(SRC))
            if isinstance(n, ast.FunctionDef) and n.name == "dispatch"
        )
        text = ast.get_source_segment(SRC, func)
        # 正控：iMessage 可用即视为可达；负控：不能只看网页在线
        self.assertIn("route_state.imessage_available", text)
        self.assertNotIn("online=self.sir_online())", text)

    def test_offline_block_is_lifted_only_by_reachability(self):
        import tempfile
        from datetime import datetime
        from pathlib import Path

        import outreach

        with tempfile.TemporaryDirectory() as tmp:
            store = outreach.Outreach(Path(tmp)) if hasattr(outreach, "Outreach") else None
            if store is None or not hasattr(store, "_intent_blocks"):
                self.skipTest("Outreach store class not found")
            with store._connect() as db:
                db.execute("UPDATE intent_presence SET offline_sent=1")
            noon = datetime(2026, 10, 28, 12, 0, tzinfo=outreach.CST)
            self.assertIn("offline", store._intent_blocks(noon, online=False))
            self.assertNotIn("offline", store._intent_blocks(noon, online=True))


if __name__ == "__main__":
    unittest.main()
