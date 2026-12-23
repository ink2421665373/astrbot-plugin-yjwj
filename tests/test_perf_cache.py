"""Tests for performance and anti-rate-limit optimizations."""

import ast
import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
import importlib
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
package = ModuleType("naraka_test_package")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("naraka_test_package", package)

poster_image = importlib.import_module("naraka_test_package.poster_image")
record_query = importlib.import_module("naraka_test_package.record_query")
mapping_config = importlib.import_module("naraka_test_package.mapping_config")


class PosterCacheTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(poster_image.configure, stroke=1, plain_paper=True)

    def test_font_and_wash_are_cached_and_respect_plain_paper_toggle(self):
        f1 = poster_image._font(24)
        f2 = poster_image._font(24)
        self.assertIs(f1, f2)

        poster_image.configure(plain_paper=True)
        plain = poster_image._wash(300, 105)
        self.assertIs(plain, poster_image._wash(300, 105))

        poster_image.configure(plain_paper=False)
        ink = poster_image._wash(300, 105)
        self.assertIsNot(plain, ink)
        self.assertIs(ink, poster_image._wash(300, 105))


class QueryCacheAndEarlyStopTests(unittest.TestCase):
    def _load_plugin_methods(self, names):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8-sig"))
        functions = [
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef)
            and n.name
            in (
                "_choose_season",
                "_latest_season",
                "_configured_season",
                "_split_lines",
                "_has_value",
                "_is_rate_limited",
                "_must_stop_after_error",
            )
        ]
        cls = next(
            n
            for n in tree.body
            if isinstance(n, ast.ClassDef) and n.name == "NarakaPlugin"
        )
        methods = [n for n in cls.body if getattr(n, "name", "") in names]
        harness = ast.ClassDef(
            name="Harness",
            bases=[],
            keywords=[],
            decorator_list=[],
            body=methods,
        )
        env = dict(
            OrderedDict=OrderedDict,
            asyncio=asyncio,
            time=time,
            logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
            DEFAULT_SERVER="163",
            MODES=record_query.MODES,
            KNOWN_HERO_NAMES={},
            HeyboxError=ValueError,
            HeyboxRateLimited=ValueError,
            HeyboxLoginRequired=ValueError,
            aiohttp=SimpleNamespace(ClientError=ValueError),
            _ReadResult=lambda **kw: SimpleNamespace(**kw),
            recent_rows=record_query.recent_rows,
            merge_season_options=mapping_config.merge_season_options,
            resolve_mode=record_query.resolve_mode,
            select_matches=record_query.select_matches,
            match_mode_counts=record_query.match_mode_counts,
            apply_hero_mappings=record_query.apply_hero_mappings,
            format_summary=record_query.format_summary,
            format_details=record_query.format_details,
            split_detail_report=record_query.split_detail_report,
            make_record=record_query.make_record,
            build_analysis_data=lambda *a, **kw: {},
            newest_match_ms=record_query.newest_match_ms,
        )
        exec(
            compile(
                ast.fix_missing_locations(
                    ast.Module(body=functions + [harness], type_ignores=[])
                ),
                "main.py",
                "exec",
            ),
            env,
        )
        return env["Harness"]

    def test_fetch_recent_pool_stops_early_when_page_shorter_than_page_size(self):
        harness_cls = self._load_plugin_methods({"_fetch_recent_pool"})
        view = harness_cls()
        rows = [dict(match_id=str(i), battle_tid="12", time=i) for i in range(10)]
        view._api = SimpleNamespace(
            match_list=AsyncMock(return_value=dict(match_list=rows))
        )

        @asynccontextmanager
        async def paced():
            yield

        view._paced = paced
        view._pagination_mode = lambda: "offset"

        result = asyncio.run(
            view._fetch_recent_pool(
                None, dict(role_id="r1", server="163"), 60, battle_tid="12", season="pre-01"
            )
        )
        self.assertEqual(len(result), 10)
        view._api.match_list.assert_awaited_once()

    def test_search_cache_caches_only_non_empty_results(self):
        harness_cls = self._load_plugin_methods(
            {"_public_search_rows", "_query_cache_ttl", "_ttl_cache_get", "_ttl_cache_set", "_number_setting"}
        )
        view = harness_cls()
        view.config = dict(query_cache_ttl_seconds=60)
        view._search_cache = OrderedDict()

        @asynccontextmanager
        async def paced():
            yield

        view._paced = paced
        found = [dict(role_id="r1", role_name="张三", server="163")]
        view._api = SimpleNamespace(
            search_public=AsyncMock(side_effect=[[], found])
        )

        first = asyncio.run(view._public_search_rows(None, "张三", limit=10))
        self.assertEqual(first, [])
        second = asyncio.run(view._public_search_rows(None, "张三", limit=10))
        self.assertEqual(second, found)
        third = asyncio.run(view._public_search_rows(None, "张三", limit=10))
        self.assertEqual(third, found)
        # Empty first response was NOT cached; non-empty second response WAS cached.
        self.assertEqual(view._api.search_public.await_count, 2)

    def test_summary_all_modes_false_and_ttl_cache_reduce_requests(self):
        harness_cls = self._load_plugin_methods(
            {"_run_read", "_number_setting", "_count_setting", "_detail_query_mode", "_refresh_enabled", "_mapping_stale_days"}
        )
        view = harness_cls()
        view.config = dict(
            enable_detail_query="全部关闭",
            summary_all_modes=False,
            query_cache_ttl_seconds=60,
            season_mappings=[dict(season_id="s1", season_name="当前季", is_current=True)],
        )
        view._auth = {}
        view._detail_cache = OrderedDict()
        view._pool_cache = OrderedDict()
        view._home_cache = OrderedDict()
        view._fetch_detail = AsyncMock(return_value=dict(data=[]))

        @asynccontextmanager
        async def session():
            yield None

        view._session = session
        view._resolve_player = AsyncMock(
            return_value=(dict(role_id="r1", role_name="玩家A", server="163"), "")
        )
        view._refresh = AsyncMock()
        view._fetch_recent_pool = AsyncMock(
            return_value=[dict(match_id="m1", battle_tid="12", hero_id="03", damage=1000)]
        )
        view._home_data = AsyncMock(
            return_value=dict(
                battle_tid="12",
                seasons=[dict(key="s1", value="当前季")],
                heroes=[],
                player_info=dict(rating=3000, level="铂金", lv=50),
                overview=[],
            )
        )
        view._error_text = str

        first = asyncio.run(view._run_read("玩家A", "12", False))
        self.assertTrue(first.ok)
        self.assertEqual(view._refresh.await_count, 1)
        self.assertEqual(view._fetch_recent_pool.await_count, 1)
        # summary_all_modes=False -> only 1 home_data call (not 6)
        self.assertEqual(view._home_data.await_count, 1)

        # Second call within TTL reuses pool & home caches and skips _refresh
        second = asyncio.run(view._run_read("玩家A", "12", False))
        self.assertTrue(second.ok)
        self.assertEqual(view._refresh.await_count, 1)
        self.assertEqual(view._fetch_recent_pool.await_count, 1)
        self.assertEqual(view._home_data.await_count, 1)

        # force_refresh=True bypasses caches and refreshes
        third = asyncio.run(view._run_read("玩家A", "12", False, force_refresh=True))
        self.assertTrue(third.ok)
        self.assertEqual(view._refresh.await_count, 2)
        self.assertEqual(view._fetch_recent_pool.await_count, 2)
        self.assertEqual(view._home_data.await_count, 2)
