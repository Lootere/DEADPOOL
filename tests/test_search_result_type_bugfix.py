import asyncio
import importlib
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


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


class FakeFile:
    def __init__(self, file_id, file_name, file_size):
        self.file_id = file_id
        self.file_name = file_name
        self.file_size = file_size
        self.caption = file_name


class TestSearchResultTypeBugFix(unittest.IsolatedAsyncioTestCase):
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
        if "umongo" in self.stubs:
            self.stubs["umongo"].Document = type("Document", (), {})
            instance_mock = MagicMock()
            instance_mock.register = lambda cls: cls
            self.stubs["umongo"].Instance.from_db = MagicMock(return_value=instance_mock)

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
        os.environ.pop("SEARCH_RESULT_TYPE", None)
        os.environ.pop("RESULT_TYPE", None)
        os.environ.pop("SINGLE_BUTTON", None)

        import info
        importlib.reload(info)
        self.info = info

        import database.users_chats_db as ucdb
        importlib.reload(ucdb)
        self.Database = ucdb.Database
        self.fake_db = self.Database.__new__(self.Database)
        self.fake_db.grp = FakeGroupCollection()
        self.fake_db.settings_col = FakeSettingsCollection()

        import utils
        importlib.reload(utils)
        self.utils = utils
        self.orig_db = utils.db
        utils.db = self.fake_db
        utils.temp.SETTINGS.clear()
        utils.temp.U_NAME = "RKMoviesBot"

        import plugins.pm_filter as pm_filter
        importlib.reload(pm_filter)
        self.pm_filter = pm_filter
        self.pm_filter.db = self.fake_db

    def tearDown(self):
        self.utils.db = self.orig_db
        self.utils.temp.SETTINGS.clear()
        self.env_patch.stop()
        self.mod_patch.stop()

    async def test_1_fresh_configuration_defaults_to_button_type(self):
        """1. Fresh configuration -> BUTTON TYPE (settings['button'] is False)."""
        self.assertFalse(self.info.SINGLE_BUTTON)
        self.assertEqual(self.info.SEARCH_RESULT_TYPE, "BUTTON")

        chat_id = -100192837465
        settings = await self.utils.get_settings(chat_id)
        self.assertFalse(settings["button"])
        self.assertEqual(settings["search_result_type"], "BUTTON")
        self.assertFalse(self.utils.is_text_result_mode(settings))

        # Verify _build_search_keyboard produces inline file buttons on fresh config
        files = [
            FakeFile("f101", "Deadpool.2024.1080p.Hindi.WEB-DL.mkv", 1500 * 1024 * 1024),
            FakeFile("f102", "Deadpool.2024.720p.Hindi.WEB-DL.mkv", 800 * 1024 * 1024),
        ]
        kb = self.pm_filter._build_search_keyboard(files, 999, "key1", "", 2, settings)
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertIn("files#f101", callbacks)
        self.assertIn("files#f102", callbacks)

    async def test_2_select_text_type_renders_text_results(self):
        """2. Select TEXT TYPE -> text results appear and inline file buttons are omitted."""
        chat_id = -100555666777
        initial = await self.utils.get_settings(chat_id)
        self.assertFalse(initial["button"])

        # Admin selects TEXT TYPE (True) via callback (passes str grp_id)
        await self.utils.save_group_settings(str(chat_id), "button", True)

        # Search loads settings using int(chat_id)
        settings = await self.utils.get_settings(int(chat_id))
        self.assertTrue(settings["button"])
        self.assertEqual(settings["search_result_type"], "TEXT")
        self.assertTrue(self.utils.is_text_result_mode(settings))

        files = [
            FakeFile("f1", "Deadpool.2024.1080p.Hindi.English.WEB-DL.mkv", 1500 * 1024 * 1024),
            FakeFile("f2", "Deadpool.2024.720p.Hindi.WEB-DL.mkv", 850 * 1024 * 1024),
        ]
        # Verify _build_search_keyboard omits inline file buttons when TEXT TYPE is active
        kb = self.pm_filter._build_search_keyboard(files, 999, "key2", "", 2, settings)
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertNotIn("files#f1", callbacks)
        self.assertNotIn("files#f2", callbacks)

        # Verify get_text renders text-based smart blocks
        fake_query = MagicMock()
        fake_query.message.chat.id = int(chat_id)
        fake_query.message.id = 42
        fake_query.from_user.id = 999
        fake_query.from_user.first_name = "Krish"

        settings["imdb"] = False
        text_output = await self.utils.get_text(settings, "0.12", files, fake_query, 2, "Deadpool")
        self.assertIn("Deadpool", text_output)
        self.assertIn("1080p", text_output)
        self.assertIn("720p", text_output)

    async def test_3_select_button_type_renders_inline_buttons_without_text_blocks(self):
        """3. Select BUTTON TYPE -> inline file buttons appear and text layout is not displayed."""
        chat_id = -100888999000
        # Start in TEXT TYPE
        await self.utils.save_group_settings(str(chat_id), "button", True)
        self.assertTrue((await self.utils.get_settings(int(chat_id)))["button"])

        # Switch to BUTTON TYPE (False) using string grp_id (as in setgs#button#True#-100888999000)
        await self.utils.save_group_settings(str(chat_id), "button", False)

        # Next search reads int(chat_id)
        settings = await self.utils.get_settings(int(chat_id))
        self.assertFalse(settings["button"])
        self.assertEqual(settings["search_result_type"], "BUTTON")
        self.assertFalse(self.utils.is_text_result_mode(settings))

        files = [
            FakeFile("file_1080", "Pushpa.2.2024.1080p.Hindi.WEB-DL.mkv", 2100 * 1024 * 1024),
            FakeFile("file_720", "Pushpa.2.2024.720p.Hindi.WEB-DL.mkv", 950 * 1024 * 1024),
        ]
        kb = self.pm_filter._build_search_keyboard(files, 999, "key3", "", 2, settings)
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertIn("files#file_1080", callbacks)
        self.assertIn("files#file_720", callbacks)

        # Verify get_text does NOT include smart_blocks when BUTTON TYPE is selected
        fake_query = MagicMock()
        fake_query.message.chat.id = int(chat_id)
        fake_query.message.id = 101
        fake_query.from_user.id = 999
        fake_query.from_user.first_name = "Krish"
        settings["imdb"] = False
        caption = await self.utils.get_text(settings, "0.05", files, fake_query, 2, "Pushpa 2")
        self.assertNotIn("files_file_1080", caption)
        self.assertNotIn("files_file_720", caption)

    async def test_4_persistence_across_bot_restart(self):
        """4. Restart bot -> selected type (both BUTTON TYPE and TEXT TYPE) persists in DB."""
        chat_id = -100444333222

        # Select TEXT TYPE for a chat that had NO prior document in db.grp (tests upsert=True)
        await self.utils.save_group_settings(str(chat_id), "button", True)

        # Simulate bot restart by clearing in-memory cache
        self.utils.temp.SETTINGS.clear()
        reloaded_text = await self.utils.get_settings(int(chat_id))
        self.assertTrue(reloaded_text["button"])
        self.assertEqual(reloaded_text["search_result_type"], "TEXT")

        # Now select BUTTON TYPE and simulate another bot restart
        await self.utils.save_group_settings(str(chat_id), "button", False)
        self.utils.temp.SETTINGS.clear()
        reloaded_button = await self.utils.get_settings(int(chat_id))
        self.assertFalse(reloaded_button["button"])
        self.assertEqual(reloaded_button["search_result_type"], "BUTTON")

    async def test_5_missing_or_invalid_configuration_falls_back_to_button_type(self):
        """5. Missing/invalid configuration -> always falls back to BUTTON TYPE (False)."""
        for invalid_val in [None, "", "invalid_mode", {}, [], 99, "False", "button", "BUTTON TYPE"]:
            self.assertFalse(
                self.utils.normalize_button_mode(invalid_val, default=False),
                f"Expected False (BUTTON TYPE) for {invalid_val!r}",
            )

        for valid_text_val in [True, 1, "True", "true", "1", "text", "TEXT", "TEXT TYPE", "text_type"]:
            self.assertTrue(
                self.utils.normalize_button_mode(valid_text_val, default=False),
                f"Expected True (TEXT TYPE) for {valid_text_val!r}",
            )

        # Corrupted DB record with invalid button value or None settings
        corrupted_chat_id = -100777888999
        self.fake_db.grp.docs[corrupted_chat_id] = {
            "id": corrupted_chat_id,
            "settings": {"button": "corrupted_value"},
        }
        self.utils.temp.SETTINGS.clear()
        loaded = await self.utils.get_settings(corrupted_chat_id)
        self.assertFalse(loaded["button"])
        self.assertEqual(loaded["search_result_type"], "BUTTON")

        # Legacy SINGLE_BUTTON="True" in environment must not force TEXT TYPE default
        self.assertFalse(self.info.resolve_default_button_setting({"SINGLE_BUTTON": "True"}))
        self.assertFalse(self.info.resolve_default_button_setting({"SEARCH_RESULT_TYPE": "INVALID"}))
        self.assertTrue(self.info.resolve_default_button_setting({"SEARCH_RESULT_TYPE": "TEXT"}))

    async def test_6_changing_type_via_setgs_callback_immediately_affects_next_search(self):
        """6. Changing type via setgs callback -> next search immediately uses the new type."""
        group_id = -100123123123
        pm_chat_id = 555666777
        admin_id = self.info.ADMINS[0] if self.info.ADMINS else 111222333
        if admin_id not in self.info.ADMINS:
            self.info.ADMINS.append(admin_id)
            self.pm_filter.ADMINS.append(admin_id)

        # 1. Initial group search & PM search both cache settings with int chat_id -> BUTTON TYPE
        grp_s1 = await self.utils.get_settings(int(group_id))
        pm_s1 = await self.utils.get_settings(int(pm_chat_id))
        self.assertFalse(grp_s1["button"])
        self.assertFalse(pm_s1["button"])

        # 2. Simulate clicking Rᴇꜱᴜʟᴛ Pᴀɢᴇ in /settings (setgs#button#False#-100123123123)
        # even while active_connection returns a DIFFERENT connected group!
        query = MagicMock()
        query.data = f"setgs#button#False#{group_id}"
        query.from_user.id = admin_id
        query.message.chat.id = group_id
        query.message.id = 77
        query.message.edit_reply_markup = AsyncMock()
        query.answer = AsyncMock()

        with patch.object(self.pm_filter, "active_connection", AsyncMock(return_value="-100999999999")), \
             patch.object(self.pm_filter, "sync_bot_api_reply_markup", AsyncMock()):
            await self.pm_filter.cb_handler(MagicMock(), query)

        # Verify target group AND PM immediately switch to TEXT TYPE (True)
        grp_s2 = await self.utils.get_settings(int(group_id))
        pm_s2 = await self.utils.get_settings(int(pm_chat_id))
        self.assertTrue(grp_s2["button"])
        self.assertTrue(pm_s2["button"])

        # 3. Simulate clicking Rᴇꜱᴜʟᴛ Pᴀɢᴇ again (setgs#button#True#-100123123123) -> switches to BUTTON TYPE
        query.data = f"setgs#button#True#{group_id}"
        with patch.object(self.pm_filter, "active_connection", AsyncMock(return_value="-100999999999")), \
             patch.object(self.pm_filter, "sync_bot_api_reply_markup", AsyncMock()):
            await self.pm_filter.cb_handler(MagicMock(), query)

        grp_s3 = await self.utils.get_settings(int(group_id))
        pm_s3 = await self.utils.get_settings(int(pm_chat_id))
        self.assertFalse(grp_s3["button"])
        self.assertFalse(pm_s3["button"])


if __name__ == "__main__":
    unittest.main()
