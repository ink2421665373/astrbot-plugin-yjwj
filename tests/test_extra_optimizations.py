"""Tests for single-pass image pipeline, login session reuse/scan feedback,
nickname candidate fields, and AI prompt binary-search trim + short-TTL cache.
"""

import ast
import asyncio
from collections import OrderedDict
import importlib
from io import BytesIO
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
package = ModuleType("naraka_test_package")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("naraka_test_package", package)

delivery = importlib.import_module("naraka_test_package.delivery")
ai = importlib.import_module("naraka_test_package.ai_analysis")
try:
    import qrcode  # noqa: F401
except ModuleNotFoundError:
    qr_stub = ModuleType("qrcode")
    qr_stub.make = lambda content: Image.new("RGB", (64, 64), "#ffffff")
    sys.modules.setdefault("qrcode", qr_stub)
login_mod = importlib.import_module("naraka_test_package.xiaoheihe_login")
mapping_views = importlib.import_module("naraka_test_package.mapping_views")


def _sample_png(width=1080, height=2200):
    img = Image.new("RGB", (width, height), "#ffffff")
    draw = ImageDraw.Draw(img)
    for y in range(40, height - 40, 120):
        draw.rectangle((40, y, width - 40, y + 30), fill="#252722")
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class ImagePipelineTests(unittest.TestCase):
    def test_single_pass_resize_and_jpeg_original_mode(self):
        raw = _sample_png(1080, 2400)
        pages = delivery.process_poster_pages(
            [raw], width=900, original_mode=True, jpeg_quality=90
        )
        self.assertEqual(len(pages), 1)
        self.assertTrue(pages[0].startswith(b"\xff\xd8"))
        with Image.open(BytesIO(pages[0])) as out:
            self.assertEqual(out.size, (900, 2000))

    def test_single_pass_resize_slice_and_budget(self):
        raw = _sample_png(1080, 2400)
        pages = delivery.process_poster_pages(
            [raw],
            width=900,
            original_mode=False,
            split_height=900,
            budget=delivery.WECHAT_IMAGE_BUDGET_BYTES,
        )
        self.assertGreaterEqual(len(pages), 2)
        for page in pages:
            self.assertTrue(page.startswith(b"\xff\xd8"))
            self.assertLessEqual(len(page), delivery.WECHAT_IMAGE_BUDGET_BYTES)

    def test_passthrough_and_bad_bytes(self):
        raw = _sample_png(400, 300)
        self.assertEqual(delivery.process_poster_pages([raw]), [raw])
        self.assertEqual(delivery.process_poster_pages([b"bad"]), [b"bad"])


class LoginSessionAndNoticeTests(unittest.TestCase):
    def test_login_clients_reuse_and_close_session(self):
        async def run():
            c1 = login_mod.XiaoheiheLoginClient("dev1")
            s1 = c1._get_session()
            self.assertIs(s1, c1._get_session())
            self.assertFalse(s1.closed)
            await c1.close()
            self.assertTrue(s1.closed)

            async with login_mod.WechatLoginClient("dev2") as c2:
                s2 = c2._get_session()
                self.assertIs(s2, c2._get_session())
                self.assertFalse(s2.closed)
            self.assertTrue(s2.closed)

        asyncio.run(run())

    def test_login_emits_scanned_notice_once_and_closes_client(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8-sig"))
        cls = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NarakaPlugin"
        )
        method = next(n for n in cls.body if getattr(n, "name", "") == "login")
        method.decorator_list = []

        states = iter([
            login_mod.LoginResult(login_mod.LoginState.SCANNED_WAITING_CONFIRM, "waiting"),
            login_mod.LoginResult(login_mod.LoginState.SCANNED_WAITING_CONFIRM, "waiting"),
            login_mod.LoginResult(
                login_mod.LoginState.SUCCESS,
                "ok",
                cookies={"pkey": "p"},
                uid="u1",
                nickname="n1",
            ),
        ])
        fake_client = SimpleNamespace(
            device_id="dev",
            poll_delay=0.0,
            request_qr=AsyncMock(
                return_value=login_mod.QRSession(
                    qr_content="qr", poll_params={}, expires_at=9999999999.0
                )
            ),
            qr_image=AsyncMock(return_value=b"png"),
            check_qr=AsyncMock(side_effect=lambda qr: next(states)),
            close=AsyncMock(),
        )

        env = dict(
            asyncio=SimpleNamespace(sleep=AsyncMock()),
            time=SimpleNamespace(time=lambda: 1000.0),
            MODE_LABEL={"wechat": "微信"},
            LoginState=login_mod.LoginState,
            create_login_client=lambda mode, dev: fake_client,
            Comp=SimpleNamespace(
                Plain=lambda text: ("plain", text),
                Image=SimpleNamespace(fromBytes=lambda data: ("image", data)),
            ),
            AstrMessageEvent=object,
            logger=SimpleNamespace(warning=lambda *a, **k: None),
        )
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main.py", "exec"), env)

        saved = []
        fake_self = SimpleNamespace(
            data_mode="wechat",
            config={"allow_group_login_qr": True},
            _login_lock=asyncio.Lock(),
            _resolve_device_id=lambda: "dev",
            _save_auth=lambda data: saved.append(data),
        )
        event = SimpleNamespace(
            is_private_chat=lambda: True,
            plain_result=lambda text: ("text", text),
            chain_result=lambda chain: ("chain", chain),
        )

        async def collect():
            return [msg async for msg in env["login"](fake_self, event)]

        outputs = asyncio.run(collect())
        scanned_msgs = [m for m in outputs if m[0] == "text" and "已扫码" in m[1]]
        self.assertEqual(len(scanned_msgs), 1)
        self.assertTrue(any(m[0] == "text" and "登录成功" in m[1] for m in outputs))
        self.assertEqual(len(saved), 1)
        fake_client.close.assert_awaited_once()


class AICacheAndTrimTests(unittest.TestCase):
    def test_binary_search_trim_handles_oversized_matches_and_overview(self):
        records = [
            dict(hero_id="1000003", damage=1000, parry=2, kills=3, weapons=["长剑60%"])
            for _ in range(50)
        ]
        overview = [dict(desc=f"赛季指标{i}", value=i * 100) for i in range(80)]
        data = ai.build_analysis_data(
            "12",
            50,
            records,
            {"1000003": "宁红夜"},
            season_name="测试赛季",
            season_body=dict(player_info=dict(rating=3000), overview=overview),
        )
        prompt = ai.analysis_prompt(data, max_matches=50, max_chars=3500)
        payload = prompt.split("\n")[-1]
        self.assertLessEqual(len(payload), 3500)
        parsed = json.loads(payload)
        self.assertEqual(parsed["match_details_provided"], len(parsed["matches"]))

    def test_ai_cache_hits_within_ttl(self):
        view = ai.AIAnalysisMixin()
        view.config = dict(ai_provider_id="chat-model", ai_persona_id="coach", query_cache_ttl_seconds=60)
        view._ai_lock = asyncio.Lock()
        view._ai_cache = OrderedDict()
        view._number_setting = lambda key, default, *limits: view.config.get(key, default)
        manager = SimpleNamespace(
            get_persona=AsyncMock(return_value=SimpleNamespace(system_prompt="教练")),
        )
        context = SimpleNamespace(
            persona_manager=manager,
            get_all_providers=lambda: [SimpleNamespace(meta=lambda: SimpleNamespace(id="chat-model"))],
            llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text="稳定输出")),
        )
        view._ai_context = context
        event = SimpleNamespace(unified_msg_origin="umo", get_platform_name=lambda: "aiocqhttp")
        data = ai.build_analysis_data(
            "12", 1, [dict(hero_id="1000003", damage=100)], {"1000003": "宁红夜"},
            season_name="全部赛季", season_body=dict(overview=[dict(desc="场次", value=10)]),
        )
        r1 = asyncio.run(view._evaluate_records(event, data))
        r2 = asyncio.run(view._evaluate_records(event, data))
        self.assertEqual(r1, "稳定输出")
        self.assertEqual(r2, "稳定输出")
        context.llm_generate.assert_awaited_once()


class NicknamePreviewFieldsTests(unittest.TestCase):
    def test_candidate_preview_includes_level_score_games(self):
        view = mapping_views.MappingViewMixin()
        view.config = {}
        view._start_query_cooldown = lambda: 0
        view._error_text = str

        @asynccontextmanager_helper
        async def session():
            yield None

        async def request_json(**kwargs):
            return {"nickname": "同名"}

        captured = {}

        def err(msg, status_code=400, **kwargs):
            captured["status"] = status_code
            captured["extra"] = kwargs.get("extra")
            return status_code, msg

        view._session = session
        view._public_search_rows = AsyncMock(
            return_value=[
                dict(role_id="r1", role_name="同名甲", server="163", level="蚀月", score="4200", games="120"),
                dict(role_id="r2", role_name="同名乙", server="163", level="黄金", score="2100", games="30"),
            ]
        )
        view._mapping_web = SimpleNamespace(
            request=SimpleNamespace(json=request_json),
            error_response=err,
            json_response=lambda v: (200, v),
        )
        asyncio.run(view.view_resolve_nickname())
        self.assertEqual(captured["status"], 409)
        self.assertEqual(captured["extra"][0]["level"], "蚀月")
        self.assertEqual(captured["extra"][0]["score"], "4200")
        self.assertEqual(captured["extra"][0]["games"], "120")

    def test_diagnostics_counts_and_clears_all_in_memory_caches(self):
        diagnostics = importlib.import_module("naraka_test_package.diagnostics")
        view = mapping_views.MappingViewMixin()
        view._diagnostics = diagnostics.DiagnosticStore()
        view._query_lock = asyncio.Lock()
        view._detail_cache = OrderedDict()
        view._pool_cache = OrderedDict([(("r1", "163", "12", "pre-01", 30), (1.0, []))])
        view._home_cache = OrderedDict([(("r1", "163", "12", "pre-01"), (1.0, {}))])
        view._ai_cache = OrderedDict([("k1", (1.0, "ok"))])
        view._mapping_web = SimpleNamespace(
            json_response=lambda value: value,
            error_response=lambda msg, status_code=400: (status_code, msg),
        )
        snap = asyncio.run(view.view_diagnostics())
        self.assertEqual(snap["cache_entries"], 3)
        cleared = asyncio.run(view.view_clear_cache())
        self.assertEqual(cleared, dict(cleared_count=3, cache_entries=0))
        self.assertEqual(len(view._pool_cache), 0)
        self.assertEqual(len(view._home_cache), 0)
        self.assertEqual(len(view._ai_cache), 0)


class ObsoleteConfigCleanupTests(unittest.TestCase):
    def test_removes_obsolete_llm_tool_keys_and_saves_once(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8-sig"))
        cls = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "NarakaPlugin"
        )
        items = [
            n
            for n in cls.body
            if (isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_OBSOLETE_CONFIG_KEYS" for t in n.targets))
            or getattr(n, "name", "") == "_cleanup_obsolete_config"
        ]
        harness = ast.ClassDef(
            name="Harness", bases=[], keywords=[], decorator_list=[], body=items
        )
        env = dict(logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None))
        exec(compile(ast.fix_missing_locations(ast.Module(body=[harness], type_ignores=[])), "main.py", "exec"), env)

        class FakeConfig(dict):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.save_calls = 0

            def save_config(self):
                self.save_calls += 1

        obj = env["Harness"]()
        obj.config = FakeConfig(
            data_mode="heybox",
            enable_llm_tools=True,
            llm_tool_send_image=True,
            llm_tool_notice_text="hi",
        )
        obj._cleanup_obsolete_config()
        self.assertEqual(dict(obj.config), {"data_mode": "heybox"})
        self.assertEqual(obj.config.save_calls, 1)

        # No-op when already clean
        obj._cleanup_obsolete_config()
        self.assertEqual(obj.config.save_calls, 1)


def asynccontextmanager_helper(fn):
    from contextlib import asynccontextmanager
    return asynccontextmanager(fn)
