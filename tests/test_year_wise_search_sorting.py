"""Comprehensive automated test suite for RKMOVIEZIP – Year-Wise Search Sorting.

Covers all 17 required test cases in Section 8 and Acceptance Criteria AC-01..AC-10:
1.  Sequel Test: Jailer (2023) indexed after Jailer 2 (2025) -> Jailer 2 (2025) first, Jailer (2023) second.
2.  Multi-Year Franchise Test: 2018, 2024, 2021, 2015 -> 2024, 2021, 2018, 2015.
3.  Same Year With Release Date: Movie A (10 Jan 2025), Movie B (14 Aug 2025) -> Movie B first, Movie A second.
4.  Same Year Without Full Release Date: deterministic tie-breaker without crashes or broken grouping.
5.  Missing Year Test: Movie A (2025), Movie B (Unknown Year), Movie C (2022) -> 2025, 2022, Unknown Year.
6.  Invalid Year Token Test: 1080p, 2160p, 1917 title without year, 9999, 0000 -> never treated as false release years.
7.  Quality Grouping Test: Jailer (2023) 480p/1080p & Jailer 2 (2025) 480p/720p -> Jailer 2 qualities grouped first, Jailer (2023) qualities grouped second.
8.  Button Type Test: Button Type search results sorted newest release first with callbacks intact.
9.  Text Type Test: Text Type search results sorted newest release first, matching Button Type order.
10. Pagination Test: 25 results spanning 2020–2026 sorted globally before Page 1/Page 2/Page 3 slicing.
11. Single Episode Series Test: S01E10, S01E02, S01E01, S01E09 -> S01E01, S01E02, S01E09, S01E10.
12. Multi-Season Series Test: S02E02, S01E02, S02E01, S01E01 -> S01E01, S01E02, S02E01, S02E02.
13. Mixed Movie and Series Search Test: year-wise sorting does not break episode sequence.
14. Oldest First Option: ascending release year order (2020 -> 2021 -> 2023 -> 2025) with missing-year last.
15. A–Z and Z–A Options: alphabetical ascending and descending ordering without breaking file delivery.
16. Existing Filter Compatibility: Quality, Language, Year, Season, and Episode filters work with release-year sorting.
17. Lock and Verification Non-Regression: File locks, ad verification, Premium checks, and Feature 46 notifications remain functional.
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
    extract_release_metadata,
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

    def __init__(
        self,
        file_id: str,
        file_name: str,
        file_size: int = int(1.2 * GB),
        caption: str | None = None,
        **extra,
    ):
        super().__init__(
            _id=file_id,
            file_id=file_id,
            file_name=file_name,
            file_size=file_size,
            file_type="video",
            caption=caption if caption is not None else file_name,
            **extra,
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
            self._docs.sort(
                key=lambda d: str(d.get("file_name", "")).lower(),
                reverse=(direction == -1),
            )
        elif field == "file_size":
            self._docs.sort(
                key=lambda d: int(d.get("file_size", 0)),
                reverse=(direction == -1),
            )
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
        result = []
        for d in sliced:
            extra = {
                k: v
                for k, v in d.items()
                if k not in ("_id", "file_id", "file_name", "file_size", "file_type", "caption")
            }
            result.append(
                FakeMediaDoc(
                    d["file_id"],
                    d["file_name"],
                    d["file_size"],
                    caption=d.get("caption"),
                    **extra,
                )
            )
        return result


class FakeMediaModel:
    def __init__(self, docs):
        self._docs = list(docs)

    def _match(self, flt):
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
                        d
                        for d in matched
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
                d
                for d in self._docs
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


class TestYearWiseSearchSortingUnitCases(unittest.TestCase):
    """Unit tests verifying Test Cases 1..7 and 11..15 directly on the sorting engine."""

    def test_case_01_sequel_test_jailer_2025_before_jailer_2023(self):
        """Test Case 1 — Sequel Test: Jailer 2 (2025) indexed first, Jailer (2023) indexed later -> 2025 first."""
        # Even if Jailer (2023) was indexed later (last in DB / first in $natural:-1),
        # Release Year DESC puts Jailer 2 (2025) first and Jailer (2023) second.
        indexed_docs = [
            FakeMediaDoc("fid_j2_2025", "Jailer 2 (2025) 1080p Tamil Proper HDRip.mkv"),
            FakeMediaDoc("fid_j1_2023", "Jailer (2023) 1080p Tamil BluRay.mkv"),
        ]
        # Reverse order simulating latest-indexed-first
        for order in (indexed_docs, list(reversed(indexed_docs))):
            sorted_res = sort_search_results(order)
            self.assertEqual([d.file_id for d in sorted_res], ["fid_j2_2025", "fid_j1_2023"])

    def test_case_02_multi_year_franchise_test(self):
        """Test Case 2 — Multi-Year Franchise Test: 2018, 2024, 2021, 2015 -> 2024, 2021, 2018, 2015."""
        docs = [
            FakeMediaDoc("fid_2018", "Deadpool Franchise Part 2 (2018) 1080p.mkv"),
            FakeMediaDoc("fid_2024", "Deadpool Franchise Part 4 (2024) 1080p.mkv"),
            FakeMediaDoc("fid_2021", "Deadpool Franchise Part 3 (2021) 1080p.mkv"),
            FakeMediaDoc("fid_2015", "Deadpool Franchise Part 1 (2015) 1080p.mkv"),
        ]
        sorted_res = sort_search_results(docs)
        self.assertEqual(
            [d.file_id for d in sorted_res],
            ["fid_2024", "fid_2021", "fid_2018", "fid_2015"],
        )

    def test_case_03_same_year_with_release_date(self):
        """Test Case 3 — Same Year With Release Date: Movie B (14 Aug 2025) before Movie A (10 Jan 2025)."""
        # Test both filename-embedded dates and stored release_date fields
        docs_in_name = [
            FakeMediaDoc("fid_jan", "Movie A (10 Jan 2025) 1080p.mkv"),
            FakeMediaDoc("fid_aug", "Movie B (14 Aug 2025) 1080p.mkv"),
        ]
        sorted_in_name = sort_search_results(docs_in_name)
        self.assertEqual([d.file_id for d in sorted_in_name], ["fid_aug", "fid_jan"])

        docs_stored = [
            FakeMediaDoc("fid_jan_s", "Movie A (2025) 1080p.mkv", release_date="2025-01-10"),
            FakeMediaDoc("fid_aug_s", "Movie B (2025) 1080p.mkv", release_date="2025-08-14"),
        ]
        sorted_stored = sort_search_results(docs_stored)
        self.assertEqual([d.file_id for d in sorted_stored], ["fid_aug_s", "fid_jan_s"])

    def test_case_04_same_year_without_full_release_date(self):
        """Test Case 4 — Same Year Without Full Release Date: deterministic tie-breaker without crashes or broken grouping."""
        docs = [
            FakeMediaDoc("fid_b_1080", "Action Hero Beta (2024) 1080p.mkv", int(2.0 * GB)),
            FakeMediaDoc("fid_a_1080", "Action Hero Alpha (2024) 1080p.mkv", int(2.0 * GB)),
            FakeMediaDoc("fid_b_480", "Action Hero Beta (2024) 480p.mkv", int(0.5 * GB)),
            FakeMediaDoc("fid_a_480", "Action Hero Alpha (2024) 480p.mkv", int(0.5 * GB)),
        ]
        sorted_1 = sort_search_results(docs)
        sorted_2 = sort_search_results(list(reversed(docs)))
        expected = ["fid_a_480", "fid_a_1080", "fid_b_480", "fid_b_1080"]
        self.assertEqual([d.file_id for d in sorted_1], expected)
        self.assertEqual([d.file_id for d in sorted_2], expected)

    def test_case_05_missing_year_test(self):
        """Test Case 5 — Missing Year Test: Movie A (2025), Movie B (Unknown Year), Movie C (2022) -> 2025, 2022, Unknown."""
        docs = [
            FakeMediaDoc("fid_unknown", "Movie B Unknown Year 1080p Hindi.mkv"),
            FakeMediaDoc("fid_2022", "Movie C (2022) 1080p Hindi.mkv"),
            FakeMediaDoc("fid_2025", "Movie A (2025) 1080p Hindi.mkv"),
        ]
        sorted_res = sort_search_results(docs)
        self.assertEqual(
            [d.file_id for d in sorted_res],
            ["fid_2025", "fid_2022", "fid_unknown"],
        )

    def test_case_06_invalid_year_token_test(self):
        """Test Case 6 — Invalid Year Token Test: 1080p, 2160p, 1917 title without year, 9999, 0000 rejected."""
        invalid_samples = [
            "Blockbuster Movie 1080p 2160p BluRay.mkv",
            "1917 1080p BluRay x264.mkv",
            "Future Movie 9999 1080p.mkv",
            "Corrupt Year 0000 720p.mkv",
            "Cinema Trailer 1920 x 1080 2048 MB.mkv",
            "Anime Show Episode 1999 720p.mkv",
        ]
        for sample in invalid_samples:
            with self.subTest(sample=sample):
                yr, dt = extract_release_metadata(sample)
                self.assertIsNone(yr, f"Expected None year for {sample!r}, got {yr!r}")
                self.assertEqual(dt, 0)

        # Verify 1917 WITH an actual release year (2019) extracts title="1917" and year=2019
        yr_valid, _ = extract_release_metadata("1917 (2019) 1080p BluRay.mkv")
        self.assertEqual(yr_valid, 2019)
        parsed_1917 = parse_smart_media_item("1917 (2019) 1080p BluRay.mkv")
        self.assertEqual(parsed_1917.title, "1917")

        # Verify invalid-year items sort AFTER valid-year items
        mixed = [
            FakeMediaDoc("fid_1917_noyear", "1917 1080p BluRay.mkv"),
            FakeMediaDoc("fid_9999", "Blockbuster 9999 2160p.mkv"),
            FakeMediaDoc("fid_2021", "Blockbuster (2021) 480p.mkv"),
        ]
        sorted_mixed = sort_search_results(mixed)
        self.assertEqual(sorted_mixed[0].file_id, "fid_2021")

    def test_case_07_quality_grouping_test(self):
        """Test Case 7 — Quality Grouping Test: Jailer 2 (2025) qualities grouped first, Jailer (2023) qualities grouped second."""
        docs = [
            FakeMediaDoc("fid_j1_480", "Jailer (2023) 480p.mkv", int(0.45 * GB)),
            FakeMediaDoc("fid_j2_720", "Jailer 2 (2025) 720p.mkv", int(1.20 * GB)),
            FakeMediaDoc("fid_j1_1080", "Jailer (2023) 1080p.mkv", int(2.40 * GB)),
            FakeMediaDoc("fid_j2_480", "Jailer 2 (2025) 480p.mkv", int(0.50 * GB)),
        ]
        sorted_res = sort_search_results(docs)
        self.assertEqual(
            [d.file_id for d in sorted_res],
            ["fid_j2_480", "fid_j2_720", "fid_j1_480", "fid_j1_1080"],
        )

    def test_case_11_single_episode_series_test(self):
        """Test Case 11 — Single Episode Series Test: S01E10, S01E02, S01E01, S01E09 -> S01E01, S01E02, S01E09, S01E10."""
        docs = [
            FakeMediaDoc("fid_e10", "Panchayat S01E10 720p.mkv"),
            FakeMediaDoc("fid_e02", "Panchayat S01E02 720p.mkv"),
            FakeMediaDoc("fid_e01", "Panchayat S01E01 720p.mkv"),
            FakeMediaDoc("fid_e09", "Panchayat S01E09 720p.mkv"),
        ]
        sorted_res = sort_search_results(docs)
        self.assertEqual(
            [d.file_id for d in sorted_res],
            ["fid_e01", "fid_e02", "fid_e09", "fid_e10"],
        )

    def test_case_12_multi_season_series_test(self):
        """Test Case 12 — Multi-Season Series Test: S02E02, S01E02, S02E01, S01E01 -> S01E01, S01E02, S02E01, S02E02."""
        docs = [
            FakeMediaDoc("fid_s02e02", "Mirzapur (2020) S02E02 1080p.mkv"),
            FakeMediaDoc("fid_s01e02", "Mirzapur (2018) S01E02 1080p.mkv"),
            FakeMediaDoc("fid_s02e01", "Mirzapur (2020) S02E01 1080p.mkv"),
            FakeMediaDoc("fid_s01e01", "Mirzapur (2018) S01E01 1080p.mkv"),
        ]
        sorted_res = sort_search_results(docs)
        self.assertEqual(
            [d.file_id for d in sorted_res],
            ["fid_s01e01", "fid_s01e02", "fid_s02e01", "fid_s02e02"],
        )

    def test_case_13_mixed_movie_and_series_search_test(self):
        """Test Case 13 — Mixed Movie and Series Search Test: year-wise sorting does not break episode sequence."""
        docs = [
            FakeMediaDoc("fid_mov_2023", "Farzi Movie Special (2023) 1080p.mkv"),
            FakeMediaDoc("fid_s01e10", "Farzi S01E10 1080p.mkv"),
            FakeMediaDoc("fid_mov_2025", "Farzi Returns (2025) 1080p.mkv"),
            FakeMediaDoc("fid_s01e02", "Farzi S01E02 1080p.mkv"),
            FakeMediaDoc("fid_s01e01", "Farzi S01E01 1080p.mkv"),
            FakeMediaDoc("fid_s02e01", "Farzi S02E01 1080p.mkv"),
        ]
        sorted_res = sort_search_results(docs)
        self.assertEqual(
            [d.file_id for d in sorted_res],
            [
                "fid_s01e01",
                "fid_s01e02",
                "fid_s01e10",
                "fid_s02e01",
                "fid_mov_2025",
                "fid_mov_2023",
            ],
        )

    def test_case_14_oldest_first_option(self):
        """Test Case 14 — Oldest First Option: ascending release year order (2020 -> 2021 -> 2023 -> 2025), missing-year last."""
        docs = [
            FakeMediaDoc("fid_2025", "Saga Part 4 (2025) 1080p.mkv"),
            FakeMediaDoc("fid_noyear", "Saga Bonus Clip 1080p.mkv"),
            FakeMediaDoc("fid_2021", "Saga Part 2 (2021) 1080p.mkv"),
            FakeMediaDoc("fid_2020", "Saga Part 1 (2020) 1080p.mkv"),
            FakeMediaDoc("fid_2023", "Saga Part 3 (2023) 1080p.mkv"),
        ]
        sorted_res = sort_search_results(docs, sort_by="oldest")
        self.assertEqual(
            [d.file_id for d in sorted_res],
            ["fid_2020", "fid_2021", "fid_2023", "fid_2025", "fid_noyear"],
        )

    def test_case_15_a_z_and_z_a_options(self):
        """Test Case 15 — A–Z and Z–A Options: alphabetical sorting while keeping qualities grouped."""
        docs = [
            FakeMediaDoc("fid_vikram", "Vikram (2022) 1080p.mkv"),
            FakeMediaDoc("fid_jailer_1080", "Jailer (2023) 1080p.mkv", int(2.0 * GB)),
            FakeMediaDoc("fid_leo", "Leo (2023) 1080p.mkv"),
            FakeMediaDoc("fid_jailer_480", "Jailer (2023) 480p.mkv", int(0.5 * GB)),
        ]
        sorted_az = sort_search_results(docs, sort_by="a_z")
        self.assertEqual(
            [d.file_id for d in sorted_az],
            ["fid_jailer_480", "fid_jailer_1080", "fid_leo", "fid_vikram"],
        )

        sorted_za = sort_search_results(docs, sort_by="z_a")
        self.assertEqual(
            [d.file_id for d in sorted_za],
            ["fid_vikram", "fid_leo", "fid_jailer_480", "fid_jailer_1080"],
        )


class TestYearWiseSearchSortingEndToEnd(unittest.IsolatedAsyncioTestCase):
    """End-to-end tests covering Test Cases 8, 9, 10, 16, and 17 through ia_filterdb and pm_filter."""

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

    async def test_cases_08_and_09_button_type_and_text_type_match_latest_release_first(self):
        """Test Cases 8 & 9 — Button Type and Text Type both sort newest release first with identical order."""
        # Scrambled insertion order with multiple years and qualities + missing year
        dataset = [
            FakeMediaDoc("fid_j1_2023_1080", "Jailer (2023) 1080p Tamil Hindi.mkv", int(2.2 * GB)),
            FakeMediaDoc("fid_j_unknown", "Jailer Making Featurette 720p Tamil.mkv", int(0.4 * GB)),
            FakeMediaDoc("fid_j2_2025_1080", "Jailer 2 (2025) 1080p Tamil Hindi.mkv", int(2.4 * GB)),
            FakeMediaDoc("fid_j1_2023_480", "Jailer (2023) 480p Tamil Hindi.mkv", int(0.6 * GB)),
            FakeMediaDoc("fid_j2_2025_480", "Jailer 2 (2025) 480p Tamil Hindi.mkv", int(0.7 * GB)),
            FakeMediaDoc("fid_j2_2025_720", "Jailer 2 (2025) 720p Tamil Hindi.mkv", int(1.3 * GB)),
        ]
        expected_ids = [
            "fid_j2_2025_480",
            "fid_j2_2025_720",
            "fid_j2_2025_1080",
            "fid_j1_2023_480",
            "fid_j1_2023_1080",
            "fid_j_unknown",
        ]
        self.ia_filterdb.Media = FakeMediaModel(dataset)
        self.ia_filterdb.clear_search_results_cache()

        chat_id = -100555111
        user_id = 919191
        await self.utils.save_group_settings(chat_id, "max_btn", True)
        await self.utils.save_group_settings(chat_id, "imdb", False)
        await self.utils.save_group_settings(chat_id, "auto_delete", False)
        await self.utils.save_group_settings(chat_id, "auto_delete_time", 0)
        await self.utils.save_group_settings(chat_id, "auto_ffilter", True)

        async def run_search_in_mode(text_mode: bool):
            await self.utils.save_group_settings(chat_id, "button", text_mode)
            msg = MagicMock()
            msg.text = "Jailer"
            msg.id = 501
            msg.chat = MagicMock(id=chat_id)
            msg.from_user = MagicMock(id=user_id, first_name="Tester", mention="Tester")
            wait_msg = MagicMock()
            wait_msg.delete = AsyncMock()
            msg.reply_sticker = AsyncMock(return_value=wait_msg)
            msg.delete = AsyncMock()
            sent_result = MagicMock(id=601)
            sent_result.delete = AsyncMock()
            msg.reply_text = AsyncMock(return_value=sent_result)
            msg.reply_photo = AsyncMock(return_value=sent_result)
            await self.pm_filter.auto_filter(MagicMock(), msg)
            return msg.reply_text.await_args

        # Test Case 8: Button Type (button=False)
        btn_call = await run_search_in_mode(text_mode=False)
        btn_rows = btn_call.kwargs["reply_markup"].inline_keyboard
        btn_file_ids = [
            b.callback_data.split("#", 1)[1]
            for row in btn_rows
            for b in row
            if b.callback_data and b.callback_data.startswith("files#")
        ]
        self.assertEqual(btn_file_ids, expected_ids)

        # Test Case 9: Text Type (button=True)
        txt_call = await run_search_in_mode(text_mode=True)
        txt_body = txt_call.args[0] if txt_call.args else txt_call.kwargs.get("text", "")
        txt_file_ids = re.findall(r"start=files_-?\d+_([A-Za-z0-9_]+)", txt_body)
        self.assertEqual(txt_file_ids, expected_ids)
        self.assertEqual(txt_file_ids, btn_file_ids)

    async def test_case_10_pagination_25_results_spanning_2020_to_2026(self):
        """Test Case 10 — Pagination Test: 25 results spanning 2020–2026 sorted globally across Pages 1, 2, 3."""
        # Create 25 movies across years 2020..2026 in scrambled insertion order
        years_scrambled = [
            2021, 2025, 2020, 2026, 2023,
            2022, 2024, 2026, 2020, 2025,
            2023, 2021, 2024, 2022, 2026,
            2020, 2025, 2024, 2021, 2023,
            2022, 2026, 2025, 2020, 2024,
        ]
        docs = [
            FakeMediaDoc(
                f"fid_{idx:02d}_{yr}",
                f"Chronicle Saga Vol {idx:02d} ({yr}) 1080p.mkv",
                int(1.5 * GB),
            )
            for idx, yr in enumerate(years_scrambled, start=1)
        ]
        self.ia_filterdb.Media = FakeMediaModel(docs)
        self.ia_filterdb.clear_search_results_cache()

        chat_id = -100666222
        await self.utils.save_group_settings(chat_id, "max_btn", True)  # 10 per page

        page1, next1, total1 = await self.ia_filterdb.get_search_results(
            chat_id, "Chronicle Saga", offset=0, filter=True
        )
        page2, next2, total2 = await self.ia_filterdb.get_search_results(
            chat_id, "Chronicle Saga", offset=10, filter=True
        )
        page3, next3, total3 = await self.ia_filterdb.get_search_results(
            chat_id, "Chronicle Saga", offset=20, filter=True
        )

        self.assertEqual(total1, 25)
        self.assertEqual(total2, 25)
        self.assertEqual(total3, 25)
        self.assertEqual(len(page1), 10)
        self.assertEqual(len(page2), 10)
        self.assertEqual(len(page3), 5)
        self.assertEqual(next1, 10)
        self.assertEqual(next2, 20)
        self.assertEqual(next3, "")

        combined = page1 + page2 + page3
        extracted_years = [extract_release_metadata(f)[0] for f in combined]
        # Verify strictly non-increasing release years across Page 1 -> Page 2 -> Page 3
        self.assertEqual(extracted_years, sorted(extracted_years, reverse=True))
        self.assertEqual(extracted_years[:4], [2026, 2026, 2026, 2026])
        self.assertEqual(extracted_years[-4:], [2020, 2020, 2020, 2020])

    async def test_case_16_existing_filter_compatibility(self):
        """Test Case 16 — Quality, Language, Year, Season, and Episode filters work with release-year sorting."""
        docs = [
            FakeMediaDoc("fid_2022_720_hin", "KGF Chapter 2 (2022) 720p Hindi.mkv"),
            FakeMediaDoc("fid_2025_1080_hin", "KGF Chapter 3 (2025) 1080p Hindi.mkv"),
            FakeMediaDoc("fid_2018_1080_hin", "KGF Chapter 1 (2018) 1080p Hindi.mkv"),
            FakeMediaDoc("fid_2025_1080_tam", "KGF Chapter 3 (2025) 1080p Tamil.mkv"),
            FakeMediaDoc("fid_s01e02", "KGF Series S01E02 1080p Hindi.mkv"),
            FakeMediaDoc("fid_s01e01", "KGF Series S01E01 1080p Hindi.mkv"),
        ]
        self.ia_filterdb.Media = FakeMediaModel(docs)
        self.ia_filterdb.clear_search_results_cache()
        chat_id = -100777333

        # Quality filter: 1080p -> series S01E01, S01E02, then 2025 movies before 2018 movie
        q_files, _, _ = await self.ia_filterdb.get_search_results(
            chat_id, "KGF", filters={"quality": "1080p"}
        )
        q_ids = [f.file_id for f in q_files]
        self.assertEqual(
            q_ids,
            ["fid_s01e01", "fid_s01e02", "fid_2025_1080_hin", "fid_2025_1080_tam", "fid_2018_1080_hin"],
        )

        # Language filter: hin -> series S01E01, S01E02, then 2025 -> 2022 -> 2018
        l_files, _, _ = await self.ia_filterdb.get_search_results(
            chat_id, "KGF", filters={"language": "hin"}
        )
        self.assertEqual(
            [f.file_id for f in l_files],
            ["fid_s01e01", "fid_s01e02", "fid_2025_1080_hin", "fid_2022_720_hin", "fid_2018_1080_hin"],
        )

        # Year filter: 2025 -> only 2025 files
        y_files, _, _ = await self.ia_filterdb.get_search_results(
            chat_id, "KGF", filters={"year": "2025"}
        )
        self.assertEqual(
            [f.file_id for f in y_files],
            ["fid_2025_1080_hin", "fid_2025_1080_tam"],
        )

        # Season filter: s01 -> S01E01 then S01E02
        s_files, _, _ = await self.ia_filterdb.get_search_results(
            chat_id, "KGF", filters={"season": "s01"}
        )
        self.assertEqual([f.file_id for f in s_files], ["fid_s01e01", "fid_s01e02"])

        # Episode filter: e02 -> S01E02
        e_files, _, _ = await self.ia_filterdb.get_search_results(
            chat_id, "KGF", filters={"episode": "e02"}
        )
        self.assertEqual([f.file_id for f in e_files], ["fid_s01e02"])

    async def test_case_17_lock_and_verification_non_regression(self):
        """Test Case 17 — File locks, ad verification, Premium checks, and Feature 46 notifications remain functional."""
        from Lootere.utils.ad_unlock_manager import AdUnlockManager, ad_unlock_manager
        from Lootere.utils.notification_engine import build_event
        from Lootere.utils.subscription_manager import subscription_manager

        self.assertIsInstance(ad_unlock_manager, AdUnlockManager)
        self.assertTrue(callable(getattr(ad_unlock_manager, "build_unlock_start_callback_data", None)))
        self.assertTrue(callable(getattr(subscription_manager, "get_user_subscription", None)))
        self.assertTrue(callable(getattr(subscription_manager.dest_mgr, "get_plan", None)))

        sample_doc = FakeMediaDoc("fid_j2", "Jailer 2 (2025) 1080p Tamil Hindi.mkv", int(2.1 * GB))
        event = build_event(sample_doc)
        self.assertEqual(event["year"], "2025")
        self.assertEqual(event["category"], "movie")








if __name__ == "__main__":
    unittest.main()
