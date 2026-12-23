"""Tests for in-group quick help commands (永劫帮助 / 战绩帮助)."""

import ast
import re
import unittest
from pathlib import Path
from types import SimpleNamespace


def _load_help_methods():
    main_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8-sig"))
    cls_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "NarakaPlugin"
    )
    methods = [
        node
        for node in cls_node.body
        if getattr(node, "name", "") in ("on_message", "_help_text")
    ]
    cls = ast.ClassDef(
        name="Plugin",
        bases=[],
        keywords=[],
        body=methods,
        decorator_list=[],
    )
    filter_stub = SimpleNamespace(
        event_message_type=lambda *a, **k: (lambda fn: fn),
        EventMessageType=SimpleNamespace(ALL="ALL"),
    )
    env = {"re": re, "filter": filter_stub, "AstrMessageEvent": object}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])), "main.py", "exec"), env)
    return env["Plugin"]


class HelpCommandTests(unittest.IsolatedAsyncioTestCase):
    def _make_plugin(self, allowed=True):
        plugin_cls = _load_help_methods()
        plugin = plugin_cls()
        plugin.config = {}
        plugin._allowed_group = lambda event: allowed
        plugin._note = lambda event, msg: ("note", msg)
        return plugin

    async def test_plain_and_slash_help_commands(self):
        plugin = self._make_plugin(allowed=True)
        for cmd in ("永劫帮助", "战绩帮助", "/永劫帮助", "/ 战绩帮助"):
            event = SimpleNamespace(message_str=cmd)
            results = [item async for item in plugin.on_message(event)]
            self.assertEqual(len(results), 1, msg=f"failed for {cmd}")
            kind, text = results[0]
            self.assertEqual(kind, "note")
            self.assertIn("战绩查询", text)
            self.assertIn("详细查询", text)
            self.assertIn("战绩分析", text)
            self.assertIn("永劫赛季", text)
            self.assertIn("永劫搜索", text)

    async def test_disallowed_group_returns_nothing(self):
        plugin = self._make_plugin(allowed=False)
        event = SimpleNamespace(message_str="永劫帮助")
        results = [item async for item in plugin.on_message(event)]
        self.assertEqual(results, [])
