"""Regression tests for Series Search Result Episode-Wise Sorting Fix (Button Type & Text Type).

Verifies all Section 8 requirements:
- Required dataset: S01E01, S01E02, S01E10, S02E01, S02E03, S04E01, S04E08, S05E01, S05E10
- Multiple qualities of S01E01 staying strictly adjacent in consistent order
- Mixed filename formats (S01E01, S01 E01, S1E1, Season 1 Episode 1, Season 01 Episode 01, 1x01)
- Release year, resolution, codec, and file size never confused with season/episode numbers
- Missing season/episode metadata placed stably after correctly parsed episodes
- Global sorting before pagination across both single-DB and multi-DB paths
- Actual Telegram Button Type rendering (Page 1, NEXT, PREVIOUS) with callbacks preserved
- Actual Telegram Text Type rendering (Page 1, NEXT, PREVIOUS)
- Switching between Button Type and Text Type yields the exact same logical episode order
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_UTILS_DIR = _ROOT / "Lootere" / "utils"

if "Lootere" not in sys.modules:
    _pkg = types.ModuleType("Lootere")
    _pkg.__path__ = [str(_ROOT / "Lootere")]
    sys.modules["Lootere"] = _pkg
if "Lootere.utils" not in sys.modules:
    _upkg = types.ModuleType("Lootere.utils")
    _upkg.__path__ = [str(_UTILS_DIR)]
    sys.modules["Lootere.utils"] = _upkg
if "Lootere.utils.smart_search_engine" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "Lootere.utils.smart_search_engine", _UTILS_DIR / "smart_search_engine.py"
    )
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["Lootere.utils.smart_search_engine"] = _mod
    _spec.loader.exec_module(_mod)

from Lootere.utils.smart_search_engine import (
    parse_smart_media_item,
    series_sort_key,
    sort_search_results,
)


GB = 1024 ** 3


class _DummyModule(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        attr = MagicMock()
        setattr(self, name, attr)
        return attr


class FakeInlineKeyboardButton:
    def __init__(self, text="", callback_data=None, url=None, **kwargs):
        self.text = text
        self.callback_data = callback_data
        self.url = url


class FakeInlineKeyboardMarkup:
    def __init__(self, inline_keyboard=None):
        self.inline_keyboard = inline_keyboard or []


class FakeMediaDoc(dict):
    """Dict + attribute access mirroring umongo Media documents."""

    def __init__(self, file_id: str, file_name: str, file_size: int):
        super().__init__(
            _id=file_id,
            file_id=file_id,
            file_name=file_name,
            file_size=file_size,
            file_type="video",
            caption=file_name,
        )

    def __getattr__(self, item):
        try:
            return self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc

    def __setattr__(self, key, value):
        self[key] = value


class FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)
        self._skip = 0
        self._limit = None

    def sort(self, field, direction=1):
        if field == "$natural" and direction == -1:
            self._docs = list(reversed(self._docs))
        elif field == "file_name":
            self._docs.sort(key=lambda d: str(d.get("file_name", "")).lower(), reverse=(direction == -1))
        elif field == "file_size":
            self._docs.sort(key=lambda d: int(d.get("file_size", 0)), reverse=(direction == -1))
        return self

    def skip(self, n):
        self._skip = int(n)
        return self

    def limit(self, n):
        self._limit = int(n)
        return self

    async def to_list(self, length=None):
        sliced = self._docs[self._skip:]
        cap = self._limit if self._limit is not None else length
        if cap is not None:
            sliced = sliced[:cap]
        return [FakeMediaDoc(d["file_id"], d["file_name"], d["file_size"]) for d in sliced]


class FakeMediaModel:
    def __init__(self, docs):
        self._docs = list(docs)

    def _match(self, flt):
        # Support basic matching against file_name/caption regexes or empty filter
        if not flt:
            return list(self._docs)
        regex = flt.get("file_name")
        if regex is None and "$and" in flt:
            matched = list(self._docs)
            for clause in flt["$and"]:
                sub_re = clause.get("file_name")
                if sub_re is not None:
                    matched = [d for d in matched if sub_re.search(d["file_name"])]
                elif "$or" in clause:
                    ors = clause["$or"]
                    matched = [
                        d for d in matched
                        if any(
                            o.get("file_name") and o["file_name"].search(d["file_name"])
                            for o in ors
                        )
                    ]
            return matched
        if regex is not None:
            return [d for d in self._docs if regex.search(d["file_name"])]
        if "$or" in flt:
            return [
                d for d in self._docs
                if any(
                    o.get("file_name") and o["file_name"].search(d["file_name"])
                    for o in flt["$or"]
                )
            ]
        return list(self._docs)

    async def count_documents(self, flt):
        return len(self._match(flt))

    def find(self, flt=None):
        return FakeCursor(self._match(flt or {}))


class FakeGroupCollection:
    def __init__(self):
        self.docs = {}

    async def find_one(self, flt):
        cid = int(flt["id"])
        doc = self.docs.get(cid)
        return dict(doc) if doc is not None else None

    async def update_one(self, flt, update, upsert=False):
        cid = int(flt["id"])
        doc = self.docs.get(cid)
        if doc is None:
            if not upsert:
                return MagicMock(matched_count=0, modified_count=0)
            doc = {"id": cid}
        if "$set" in update:
            for k, v in update["$set"].items():
                doc[k] = dict(v) if isinstance(v, dict) else v
        self.docs[cid] = doc
        return MagicMock(matched_count=1, modified_count=1)


class FakeSettingsCollection:
    def __init__(self):
        self.docs = {}

    async def find_one(self, flt):
        name = flt.get("name")
        doc = self.docs.get(name)
        return dict(doc) if doc is not None else None

    async def update_one(self, flt, update, upsert=False):
        name = flt.get("name")
        doc = self.docs.get(name)
        if doc is None:
            if not upsert:
                return MagicMock(matched_count=0, modified_count=0)
            doc = {"name": name}
        if "$set" in update:
            doc.update(update["$set"])
        self.docs[name] = doc
        return MagicMock(matched_count=1, modified_count=1)


def _make_good_doctor_dataset():
    """Scrambled/reverse-chronological MongoDB insertion order reproducing the exact screenshot bug.

    Includes:
    - S01E01 (multiple qualities: 480p, 720p, 1080p, 4K)
    - S01E02, S01E10
    - S02E01, S02E03
    - S04E01, S04E08
    - S05E01 (multiple qualities), S05E10
    - Mixed filename formats (S01E01, S01 E01, S1E1, Season 1 Episode 2, Season 02 Episode 01, 2x03)
    - Missing season/episode metadata (Special Trailer)
    """
    return [
        # Uploaded earlier in DB (would have been pushed to page 2+ under old $natural:-1 bug!)
        FakeMediaDoc("fid_s01e10", "The Good Doctor 2017 S01E10 720p Hindi.mkv", int(1.10 * GB)),
        FakeMediaDoc("fid_s02e01", "The Good Doctor Season 02 Episode 01 720p Hindi.mkv", int(1.15 * GB)),
        FakeMediaDoc("fid_s01e02", "The Good Doctor Season 1 Episode 2 720p Hindi.mkv", int(1.05 * GB)),
        FakeMediaDoc("fid_s02e03", "The Good Doctor 2x03 720p Hindi.mkv", int(1.20 * GB)),
        FakeMediaDoc("fid_s01e01_1080", "The Good Doctor 2017 S01 E01 1080p Hindi.mkv", int(2.10 * GB)),
        FakeMediaDoc("fid_s01e01_480", "The Good Doctor 2017 S1E1 480p Hindi.mkv", int(0.45 * GB)),
        FakeMediaDoc("fid_missing_meta", "The Good Doctor 2017 Official Trailer 1080p 1920x1080.mkv", int(0.25 * GB)),
        FakeMediaDoc("fid_s01e01_4k", "The Good Doctor 2017 S01E01 2160p 4K Hindi.mkv", int(4.20 * GB)),
        # Uploaded most recently in DB (these filled Page 1 under the old page-first bug!)
        FakeMediaDoc("fid_s05e10", "The Good Doctor 2021 S05E10 1080p Hindi.mkv", int(3.40 * GB)),
        FakeMediaDoc("fid_s05e01_1080", "The Good Doctor 2021 S05E01 1080p Hindi.mkv", int(3.52 * GB)),
        FakeMediaDoc("fid_s05e01_480", "The Good Doctor Season 05 Episode 01 480p Hindi.mkv", int(1.25 * GB)),
        FakeMediaDoc("fid_s05e01_720", "The Good Doctor Season 05 Episode 01 720p Hindi.mkv", int(2.22 * GB)),
        FakeMediaDoc("fid_s04e08", "The Good Doctor 2020 S04E08 1080p Hindi.mkv", int(2.87 * GB)),
        FakeMediaDoc("fid_s04e01", "The Good Doctor 2020 S04E01 1080p Hindi.mkv", int(2.87 * GB)),
        FakeMediaDoc("fid_s01e01_720", "The Good Doctor 2017 S01E01 720p Hindi.mkv", int(1.26 * GB)),
    ]


EXPECTED_GLOBAL_ORDER = [
    "fid_s01e01_480",   # S01E01 480p
    "fid_s01e01_720",   # S01E01 720p
    "fid_s01e01_1080",  # S01E01 1080p
    "fid_s01e01_4k",    # S01E01 4K
    "fid_s01e02",       # S01E02
    "fid_s01e10",       # S01E10 (numeric: after E02, not between E01 and E02)
    "fid_s02e01",       # S02E01
    "fid_s02e03",       # S02E03
    "fid_s04e01",       # S04E01 (never before S01E02!)
    "fid_s04e08",       # S04E08
    "fid_s05e01_480",   # S05E01 480p
    "fid_s05e01_720",   # S05E01 720p
    "fid_s05e01_1080",  # S05E01 1080p
    "fid_s05e10",       # S05E10
    "fid_missing_meta", # Missing season/episode -> stably placed after parsed episodes
]


class TestEpisodeParserAndSharedSortingEngine(unittest.TestCase):
    def test_episode_parser_supported_formats_and_negative_guards(self):
        """Parser extracts season/episode across all required formats without false positives."""
        cases = [
            ("The Good Doctor S01E01 720p.mkv", 1, 1, "720p"),
            ("The Good Doctor S01 E01 1080p.mkv", 1, 1, "1080p"),
            ("The Good Doctor S1E1 480p.mkv", 1, 1, "480p"),
            ("The Good Doctor Season 1 Episode 1 720p.mkv", 1, 1, "720p"),
            ("The Good Doctor Season 01 Episode 01 1080p.mkv", 1, 1, "1080p"),
            ("The Good Doctor 1x01 720p.mkv", 1, 1, "720p"),
            ("The Good Doctor 02x10 1080p.mkv", 2, 10, "1080p"),
        ]
        for fname, exp_s, exp_e, exp_q in cases:
            with self.subTest(fname=fname):
                parsed = parse_smart_media_item(fname)
                self.assertEqual(parsed.category, "series")
                self.assertEqual(parsed.season, exp_s)
                self.assertEqual(parsed.episode, exp_e)
                self.assertEqual(parsed.quality, exp_q)
                self.assertEqual(parsed.title, "The Good Doctor")

        # Negative guards: release year, resolution, codec, file size must NOT become season/episode
        non_series = [
            "The Good Doctor 2017 1080p 1920x1080 1.26GB.mkv",
            "The Good Doctor 2024 720p 10 x264.mkv",
            "The Good Doctor Promo 480p 500MB.mkv",
        ]
        for fname in non_series:
            with self.subTest(non_series=fname):
                parsed = parse_smart_media_item(fname)
                self.assertIsNone(parsed.season)
                self.assertIsNone(parsed.episode)

    def test_shared_sort_function_numeric_order_and_quality_grouping(self):
        """sort_search_results produces exact season -> episode -> quality -> size order."""
        dataset = _make_good_doctor_dataset()
        sorted_docs = sort_search_results(dataset)
        self.assertEqual([d.file_id for d in sorted_docs], EXPECTED_GLOBAL_ORDER)


class TestSeriesEpisodeSortingEndToEnd(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stub_names = [
            "pyrogram",
            "pyrogram.file_id",
            "pyrogram.errors",
            "pyrogram.errors.exceptions",
            "pyrogram.errors.exceptions.bad_request_400",
            "pyrogram.types",
            "pyrogram.enums",
            "pyrogram.raw",
            "pyrogram.raw.all",
            "pyrogram.raw.types",
            "pyrogram.raw.types.messages",
            "pyrogram.session",
            "pymongo",
            "pymongo.errors",
            "umongo",
            "motor",
            "motor.motor_asyncio",
            "marshmallow",
            "marshmallow.exceptions",
            "fuzzywuzzy",
            "imdb",
            "pytz",
            "bs4",
            "requests",
            "aiohttp",
            "aiohttp.web",
            "shortzy",
            "dotenv",
            "telegram",
        ]
        self.stubs = {}
        for mod_name in stub_names:
            if mod_name not in sys.modules:
                self.stubs[mod_name] = _DummyModule(mod_name)

        if "pyrogram" in self.stubs:
            self.stubs["pyrogram"].Client = type(
                "Client",
                (),
                {
                    "__init__": lambda self, *a, **kw: None,
                    "on_message": staticmethod(lambda *a, **kw: (lambda fn: fn)),
                    "on_callback_query": staticmethod(lambda *a, **kw: (lambda fn: fn)),
                },
            )
        if "pyrogram.types" in self.stubs:
            self.stubs["pyrogram.types"].InlineKeyboardButton = FakeInlineKeyboardButton
            self.stubs["pyrogram.types"].InlineKeyboardMarkup = FakeInlineKeyboardMarkup
        if "pyrogram.errors" in self.stubs:
            self.stubs["pyrogram.errors"].MessageNotModified = type("MessageNotModified", (Exception,), {})
        if "umongo" in self.stubs:
            self.stubs["umongo"].Document = type("Document", (), {})
            instance_mock = MagicMock()
            instance_mock.register = lambda cls: cls
            self.stubs["umongo"].Instance.from_db = MagicMock(return_value=instance_mock)
        if "pytz" in self.stubs:
            from datetime import timezone as _tz
            self.stubs["pytz"].timezone = lambda _name: _tz.utc

        self.mod_patch = patch.dict(sys.modules, self.stubs)
        self.mod_patch.start()

        self.env_patch = patch.dict(
            os.environ,
            {
                "API_ID": "12345",
                "API_HASH": "0123456789abcdef0123456789abcdef",
                "BOT_TOKEN": "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
            },
            clear=False,
        )
        self.env_patch.start()

        import info
        importlib.reload(info)
        self.info = info

        import database.users_chats_db as ucdb
        importlib.reload(ucdb)
        self.fake_db = ucdb.Database.__new__(ucdb.Database)
        self.fake_db.grp = FakeGroupCollection()
        self.fake_db.settings_col = FakeSettingsCollection()

        import utils
        importlib.reload(utils)
        self.utils = utils
        utils.db = self.fake_db
        utils.temp.SETTINGS.clear()
        utils.temp.U_NAME = "RKMoviesBot"

        import database.ia_filterdb as ia_filterdb
        importlib.reload(ia_filterdb)
        self.ia_filterdb = ia_filterdb
        self.ia_filterdb.clear_search_results_cache()
        self.ia_filterdb.Media = FakeMediaModel(_make_good_doctor_dataset())
        self.ia_filterdb.multi_db_manager.has_multiple_active_dbs = lambda: False

        import plugins.pm_filter as pm_filter
        importlib.reload(pm_filter)
        self.pm_filter = pm_filter
        self.pm_filter.db = self.fake_db
        self.pm_filter.get_search_results = self.ia_filterdb.get_search_results
        self.pm_filter.get_settings = self.utils.get_settings
        self.pm_filter.get_text = self.utils.get_text
        self.pm_filter.get_sponsor_button = AsyncMock(return_value=None)
        self.pm_filter.apply_search_keyboard_style = lambda btn: btn
        self.pm_filter.sync_bot_api_reply_markup = AsyncMock(return_value=None)

    def tearDown(self):
        self.ia_filterdb.clear_search_results_cache()
        self.utils.temp.SETTINGS.clear()
        self.env_patch.stop()
        self.mod_patch.stop()

    async def test_single_db_global_sort_and_pagination_next_previous(self):
        """Single-DB get_search_results sorts all 15 files globally before slicing pages of 10."""
        chat_id = -100777111
        await self.utils.save_group_settings(chat_id, "max_btn", True)  # page size = 10

        page1, next1, total1 = await self.ia_filterdb.get_search_results(
            chat_id, "The Good Doctor", offset=0, filter=True, sort_by="season"
        )
        self.assertEqual(total1, len(EXPECTED_GLOBAL_ORDER))
        self.assertEqual(next1, 10)
        self.assertEqual([f.file_id for f in page1], EXPECTED_GLOBAL_ORDER[:10])

        # NEXT page (offset=10)
        page2, next2, total2 = await self.ia_filterdb.get_search_results(
            chat_id, "The Good Doctor", offset=10, filter=True, sort_by="season"
        )
        self.assertEqual(total2, len(EXPECTED_GLOBAL_ORDER))
        self.assertEqual(next2, "")
        self.assertEqual([f.file_id for f in page2], EXPECTED_GLOBAL_ORDER[10:])

        # PREVIOUS page (back to offset=0) -> exact same order
        page1_again, next1_again, _ = await self.ia_filterdb.get_search_results(
            chat_id, "The Good Doctor", offset=0, filter=True, sort_by="season"
        )
        self.assertEqual(next1_again, 10)
        self.assertEqual([f.file_id for f in page1_again], EXPECTED_GLOBAL_ORDER[:10])

    async def test_multi_db_global_sort_across_multiple_clusters_before_pagination(self):
        """Multi-DB search merges and globally sorts all episodes across DB nodes before slicing."""
        from tests.test_feature3_multi_mongodb import create_mock_node
        from Lootere.utils.multidb_manager import MultiMongoDBManager

        dataset = _make_good_doctor_dataset()
        # Split scrambled dataset across 2 DB nodes (plus 1 overlapping duplicate)
        node1_docs = [dict(d) for d in dataset[:8]]
        node2_docs = [dict(d) for d in dataset[7:]]  # index 7 overlaps to test dedup

        manager = MultiMongoDBManager()
        manager.nodes["primary"] = create_mock_node(
            "primary", "Primary DB", "mongodb+srv://u:p@c1.mongodb.net/", initial_docs=node1_docs
        )
        manager.nodes["db2"] = create_mock_node(
            "db2", "Secondary DB 2", "mongodb+srv://u:p@c2.mongodb.net/", initial_docs=node2_docs
        )
        manager.active_target_id = "primary"

        page1, next1, total1 = await manager.search_media(
            mongo_filter={},
            sort_fields={"season": ("$natural", -1)},
            sort_by="season",
            offset=0,
            max_results=10,
            season_sort_fn=series_sort_key,
        )
        page2, next2, total2 = await manager.search_media(
            mongo_filter={},
            sort_fields={"season": ("$natural", -1)},
            sort_by="season",
            offset=10,
            max_results=10,
            season_sort_fn=series_sort_key,
        )

        self.assertEqual(total1, len(EXPECTED_GLOBAL_ORDER))
        self.assertEqual(total2, len(EXPECTED_GLOBAL_ORDER))
        self.assertEqual(next1, 10)
        self.assertEqual(next2, "")
        self.assertEqual([f.file_id for f in page1] + [f.file_id for f in page2], EXPECTED_GLOBAL_ORDER)

    async def test_telegram_button_type_and_text_type_and_mode_switching_match_exactly(self):
        """Verify actual Telegram Button Type & Text Type rendering across Page 1 -> NEXT -> PREVIOUS."""
        chat_id = -100888222
        user_id = 424242
        key = f"{chat_id}-9001"
        await self.utils.save_group_settings(chat_id, "max_btn", True)
        await self.utils.save_group_settings(chat_id, "imdb", False)
        self.pm_filter.BUTTONS[key] = "The Good Doctor"
        self.pm_filter.SEARCH_FILTERS[key] = {}

        # --- PART 1: BUTTON TYPE (button=False) ---
        await self.utils.save_group_settings(chat_id, "button", False)
        button_captured_markups = []

        async def fake_edit_markup(query_obj, btn):
            button_captured_markups.append(btn)

        self.pm_filter.edit_styled_reply_markup = fake_edit_markup

        async def run_button_page(offset):
            query = MagicMock()
            query.data = f"next_{user_id}_{key}_{offset}"
            query.from_user = MagicMock(id=user_id, first_name="Tester")
            query.message = MagicMock(chat=MagicMock(id=chat_id), id=9001, photo=None)
            query.answer = AsyncMock()
            await self.pm_filter.next_page(MagicMock(), query)
            btn_rows = button_captured_markups[-1]
            file_buttons = [
                b for row in btn_rows for b in row
                if b.callback_data and b.callback_data.startswith("files#")
            ]
            return file_buttons

        btn_page1 = await run_button_page(0)
        btn_page2 = await run_button_page(10)
        btn_page1_back = await run_button_page(0)

        btn_ids_p1 = [b.callback_data.split("#", 1)[1] for b in btn_page1]
        btn_ids_p2 = [b.callback_data.split("#", 1)[1] for b in btn_page2]
        btn_ids_p1_back = [b.callback_data.split("#", 1)[1] for b in btn_page1_back]

        self.assertEqual(btn_ids_p1, EXPECTED_GLOBAL_ORDER[:10])
        self.assertEqual(btn_ids_p2, EXPECTED_GLOBAL_ORDER[10:])
        self.assertEqual(btn_ids_p1_back, EXPECTED_GLOBAL_ORDER[:10])

        # Verify button labels show S01E01 qualities first, then E02 S01, E10 S01, E01 S02, E03 S02, E01 S04, E08 S04
        self.assertIn("E01 S01", btn_page1[0].text)
        self.assertIn("E01 S01", btn_page1[3].text)
        self.assertIn("E02 S01", btn_page1[4].text)
        self.assertIn("E10 S01", btn_page1[5].text)
        self.assertIn("E01 S02", btn_page1[6].text)
        self.assertIn("E03 S02", btn_page1[7].text)
        self.assertIn("E01 S04", btn_page1[8].text)
        self.assertIn("E08 S04", btn_page1[9].text)
        self.assertIn("E01 S05", btn_page2[0].text)
        self.assertIn("E10 S05", btn_page2[3].text)

        # --- PART 2: SWITCH TO TEXT TYPE (button=True) ---
        await self.utils.save_group_settings(chat_id, "button", True)

        async def run_text_page(offset):
            query = MagicMock()
            query.data = f"next_{user_id}_{key}_{offset}"
            query.from_user = MagicMock(id=user_id, first_name="Tester")
            query.message = MagicMock(chat=MagicMock(id=chat_id), id=9001, photo=None)
            query.message.edit_text = AsyncMock()
            query.answer = AsyncMock()
            await self.pm_filter.next_page(MagicMock(), query)
            call_kwargs = query.message.edit_text.await_args.kwargs
            rendered_text = call_kwargs["text"]
            markup_rows = call_kwargs["reply_markup"].inline_keyboard
            # Ensure Text Type has NO inline file buttons
            inline_file_btns = [
                b for row in markup_rows for b in row
                if b.callback_data and b.callback_data.startswith("files#")
            ]
            self.assertEqual(inline_file_btns, [])
            # Extract ordered file_ids from rendered start=files_<chat_id>_<file_id> links
            link_ids = re.findall(r"start=files_-?\d+_([A-Za-z0-9_]+)", rendered_text)
            return rendered_text, link_ids

        txt_p1, txt_ids_p1 = await run_text_page(0)
        txt_p2, txt_ids_p2 = await run_text_page(10)
        txt_p1_back, txt_ids_p1_back = await run_text_page(0)

        # Exact same logical episode order in Text Type as in Button Type!
        self.assertEqual(txt_ids_p1, btn_ids_p1)
        self.assertEqual(txt_ids_p2, btn_ids_p2)
        self.assertEqual(txt_ids_p1_back, btn_ids_p1)
        self.assertEqual(txt_ids_p1 + txt_ids_p2, EXPECTED_GLOBAL_ORDER)

        # Verify S01E01 appears before S01E02 before S01E10 before S02E01 before S04E01 in Text Type HTML
        self.assertLess(txt_p1.index("E01 S01"), txt_p1.index("E02 S01"))
        self.assertLess(txt_p1.index("E02 S01"), txt_p1.index("E10 S01"))
        self.assertLess(txt_p1.index("E10 S01"), txt_p1.index("E01 S02"))
        self.assertLess(txt_p1.index("E01 S02"), txt_p1.index("E01 S04"))

        # --- PART 3: SWITCH BACK TO BUTTON TYPE ---
        await self.utils.save_group_settings(chat_id, "button", False)
        btn_page1_switched_back = await run_button_page(0)
        self.assertEqual(
            [b.callback_data.split("#", 1)[1] for b in btn_page1_switched_back],
            EXPECTED_GLOBAL_ORDER[:10],
        )

    async def test_auto_filter_initial_search_both_modes_render_exact_sorted_order(self):
        """Verify auto_filter initial search message outputs identical sorted episode order in Button Type & Text Type."""
        chat_id = -100999333
        user_id = 515151
        await self.utils.save_group_settings(chat_id, "max_btn", True)
        await self.utils.save_group_settings(chat_id, "imdb", False)
        await self.utils.save_group_settings(chat_id, "auto_delete", False)
        await self.utils.save_group_settings(chat_id, "auto_delete_time", 0)
        await self.utils.save_group_settings(chat_id, "auto_ffilter", True)

        async def invoke_auto_filter(button_mode: bool):
            await self.utils.save_group_settings(chat_id, "button", button_mode)
            msg = MagicMock()
            msg.text = "The Good Doctor"
            msg.id = 777
            msg.chat = MagicMock(id=chat_id)
            msg.from_user = MagicMock(id=user_id, first_name="Tester", mention="Tester")
            wait_msg = MagicMock()
            wait_msg.delete = AsyncMock()
            msg.reply_sticker = AsyncMock(return_value=wait_msg)
            msg.delete = AsyncMock()
            sent_result = MagicMock(id=888)
            sent_result.delete = AsyncMock()
            msg.reply_text = AsyncMock(return_value=sent_result)
            msg.reply_photo = AsyncMock(return_value=sent_result)
            await self.pm_filter.auto_filter(MagicMock(), msg)
            return msg.reply_text.await_args

        # 1. Button Type (button=False)
        btn_call = await invoke_auto_filter(button_mode=False)
        btn_markup = btn_call.kwargs["reply_markup"].inline_keyboard
        btn_file_ids = [
            b.callback_data.split("#", 1)[1]
            for row in btn_markup
            for b in row
            if b.callback_data and b.callback_data.startswith("files#")
        ]
        self.assertEqual(btn_file_ids, EXPECTED_GLOBAL_ORDER[:10])

        # 2. Text Type (button=True)
        txt_call = await invoke_auto_filter(button_mode=True)
        txt_markup = txt_call.kwargs["reply_markup"].inline_keyboard
        txt_inline_file_btns = [
            b for row in txt_markup for b in row
            if b.callback_data and b.callback_data.startswith("files#")
        ]
        self.assertEqual(txt_inline_file_btns, [])
        txt_body = txt_call.args[0] if txt_call.args else txt_call.kwargs.get("text", "")
        txt_file_ids = re.findall(r"start=files_-?\d+_([A-Za-z0-9_]+)", txt_body)
        self.assertEqual(txt_file_ids, EXPECTED_GLOBAL_ORDER[:10])
        self.assertEqual(txt_file_ids, btn_file_ids)


if __name__ == "__main__":
    unittest.main()
