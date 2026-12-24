"""Tests for nicknames containing spaces across chat commands."""

import ast
import re
import unittest
from pathlib import Path
from types import SimpleNamespace


def _load_on_message():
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
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])),
            "main.py",
            "exec",
        ),
        env,
    )
    return env["Plugin"]


class SpaceNicknameTests(unittest.IsolatedAsyncioTestCase):
    def _make_plugin(self):
        plugin_cls = _load_on_message()
        plugin = plugin_cls()
        plugin.config = {}
        plugin.recorded = []
        plugin._allowed_group = lambda event: True
        plugin._note = lambda event, msg: ("note", msg)

        async def query_records(event, player, mode, **kwargs):
            plugin.recorded.append(("query", player, mode, kwargs))
            yield "ok"

        async def unbind(event, nickname):
            plugin.recorded.append(("unbind", nickname))
            yield "ok"

        async def search(event, nickname):
            plugin.recorded.append(("search", nickname))
            yield "ok"

        async def stats(event, *args):
            plugin.recorded.append(("stats", args))
            yield "ok"

        plugin._query_records = query_records
        plugin._unbind = unbind
        plugin.search = search
        plugin.stats = stats
        return plugin

    async def test_unquoted_nicknames_with_spaces_and_modes(self):
        plugin = self._make_plugin()
        cases = [
            ("战绩查询 Foo Bar", ("query", "Foo Bar", "", False)),
            ("战绩查询 Foo  Bar", ("query", "Foo  Bar", "", False)),
            ("战绩查询 Foo Bar 双排", ("query", "Foo Bar", "双排", False)),
            ("详细查询 Foo Bar 天人之战三排 强制刷新", ("query", "Foo Bar", "天人之战三排", True)),
            ("/战绩分析 A B C --refresh", ("query", "A B C", "", True)),
        ]
        for msg, expected in cases:
            plugin.recorded.clear()
            out = [item async for item in plugin.on_message(SimpleNamespace(message_str=msg))]
            self.assertEqual(out, ["ok"], msg)
            kind, player, mode, kwargs = plugin.recorded[0]
            self.assertEqual((kind, player, mode, kwargs["force_refresh"]), expected, msg)

    async def test_quoted_nicknames_preserve_spaces_and_mode_like_suffixes(self):
        plugin = self._make_plugin()
        out = [
            item
            async for item in plugin.on_message(
                SimpleNamespace(message_str='战绩查询 "Team 双排" 12 强制刷新')
            )
        ]
        self.assertEqual(out, ["ok"])
        kind, player, mode, kwargs = plugin.recorded[0]
        self.assertEqual((kind, player, mode, kwargs["force_refresh"]), ("query", "Team 双排", "12", True))

        plugin.recorded.clear()
        out = [
            item
            async for item in plugin.on_message(
                SimpleNamespace(message_str="战绩查询 'Player 5'")
            )
        ]
        self.assertEqual(out, ["ok"])
        kind, player, mode, kwargs = plugin.recorded[0]
        self.assertEqual((kind, player, mode, kwargs["force_refresh"]), ("query", "Player 5", "", False))

    async def test_unbind_search_and_season_with_space_nicknames(self):
        plugin = self._make_plugin()

        await self._collect(plugin, "战绩解绑 Foo Bar")
        self.assertEqual(plugin.recorded[-1], ("unbind", "Foo Bar"))

        await self._collect(plugin, '永劫搜索 "Foo Bar"')
        self.assertEqual(plugin.recorded[-1], ("search", "Foo Bar"))

        await self._collect(plugin, "/永劫搜索 Foo  Bar")
        self.assertEqual(plugin.recorded[-1], ("search", "Foo  Bar"))

        await self._collect(plugin, "永劫赛季 Foo Bar")
        self.assertEqual(plugin.recorded[-1], ("stats", ("Foo Bar",)))

        await self._collect(plugin, "/永劫赛季 Foo Bar 双排")
        self.assertEqual(plugin.recorded[-1], ("stats", ("Foo Bar", "双排")))

        await self._collect(plugin, "永劫赛季 Foo Bar 双排")
        self.assertEqual(plugin.recorded[-1], ("stats", ("Foo Bar", "双排")))

        await self._collect(plugin, "永劫赛季 Foo Bar 双排 列表")
        self.assertEqual(plugin.recorded[-1], ("stats", ("Foo Bar", "双排", "列表")))

        await self._collect(plugin, '永劫赛季 "Team 双排" 天人三排 吞天')
        self.assertEqual(plugin.recorded[-1], ("stats", ("Team 双排", "天人三排", "吞天")))

    async def _collect(self, plugin, text):
        return [item async for item in plugin.on_message(SimpleNamespace(message_str=text))]
