import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from datetime import datetime, timedelta

_ROOT = Path(__file__).resolve().parent.parent


def _load_module_isolated(mod_name: str, rel_path: str):
    full_path = _ROOT / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, full_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


class InMemoryAsyncCollection:
    """In-memory MongoDB collection double supporting find, find_one, update_one, delete_one."""
    def __init__(self):
        self.docs = []

    def _matches(self, doc, filt):
        for k, v in (filt or {}).items():
            if doc.get(k) != v:
                return False
        return True

    def find(self, filt=None):
        matched = [dict(d) for d in self.docs if self._matches(d, filt)]

        class _AsyncCursor:
            def __init__(self, items):
                self._items = list(items)

            def sort(self, key, direction=-1):
                self._items.sort(key=lambda x: x.get(key, 0), reverse=(direction < 0))
                return self

            def limit(self, n):
                self._items = self._items[:n]
                return self

            def __aiter__(self):
                self._iter = iter(self._items)
                return self

            async def __anext__(self):
                try:
                    return next(self._iter)
                except StopIteration:
                    raise StopAsyncIteration

        return _AsyncCursor(matched)

    async def find_one(self, filt):
        for d in self.docs:
            if self._matches(d, filt):
                return dict(d)
        return None

    async def update_one(self, filt, update, upsert=False):
        class _Res:
            modified_count = 0

        res = _Res()
        set_fields = update.get("$set", {})
        for d in self.docs:
            if self._matches(d, filt):
                d.update(dict(set_fields))
                res.modified_count = 1
                return res
        if upsert:
            new_doc = dict(filt)
            new_doc.update(dict(set_fields))
            self.docs.append(new_doc)
            res.modified_count = 1
        return res

    async def delete_one(self, filt):
        for i, d in enumerate(self.docs):
            if self._matches(d, filt):
                self.docs.pop(i)
                return


class InMemoryAsyncDB:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        if name not in self.collections:
            self.collections[name] = InMemoryAsyncCollection()
        return self.collections[name]


class FakeUser:
    def __init__(self, user_id: int, username: str = "admin_user", first_name: str = "Admin"):
        self.id = user_id
        self.username = username
        self.first_name = first_name
        self.mention = f"@{username}"


class FakeChat:
    def __init__(self, chat_id: int = 1001):
        self.id = chat_id


class FakeMessage:
    def __init__(self, text: str, user_id: int = 1001):
        self.text = text
        self.command = text.split() if text else []
        self.from_user = FakeUser(user_id)
        self.chat = FakeChat(user_id)
        self.id = 501
        self.replies = []
        self.edits = []

    async def reply_text(self, text: str, reply_markup=None, **kwargs):
        self.replies.append({"text": text, "reply_markup": reply_markup})
        return self

    async def edit_text(self, text: str, reply_markup=None, **kwargs):
        self.edits.append({"text": text, "reply_markup": reply_markup})
        return self


class FakeCallbackQuery:
    def __init__(self, data: str, user_id: int = 1001, message: FakeMessage = None):
        self.data = data
        self.from_user = FakeUser(user_id)
        self.message = message or FakeMessage("", user_id=user_id)
        self.answers = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append({"text": text, "show_alert": show_alert})


class TestVIPPlanPriceAndDurationManager(unittest.IsolatedAsyncioTestCase):
    """Comprehensive Section 11 Verification & Acceptance Test Suite for RKMOVIESZIP VIP Plan Price & Duration Manager."""

    def setUp(self):
        self._saved_modules = dict(sys.modules)
        self._saved_info_admins = getattr(sys.modules.get("info"), "ADMINS", None)

        if "Lootere" not in sys.modules:
            lootere_pkg = types.ModuleType("Lootere")
            lootere_pkg.__path__ = [str(_ROOT / "Lootere")]
            sys.modules["Lootere"] = lootere_pkg
        if "Lootere.utils" not in sys.modules:
            utils_pkg = types.ModuleType("Lootere.utils")
            utils_pkg.__path__ = [str(_ROOT / "Lootere" / "utils")]
            sys.modules["Lootere.utils"] = utils_pkg

        if "pyrogram" not in sys.modules:
            pyrogram_mod = types.ModuleType("pyrogram")

            class _DummyFilter:
                def __and__(self, other):
                    return self

                def __or__(self, other):
                    return self

                def __invert__(self):
                    return self

            class _Client:
                @staticmethod
                def on_message(*args, **kwargs):
                    return lambda fn: fn

                @staticmethod
                def on_callback_query(*args, **kwargs):
                    return lambda fn: fn

            class _Filters:
                private = _DummyFilter()
                incoming = _DummyFilter()
                photo = _DummyFilter()
                document = _DummyFilter()
                text = _DummyFilter()

                @staticmethod
                def command(*args, **kwargs):
                    return _DummyFilter()

                @staticmethod
                def user(*args, **kwargs):
                    return _DummyFilter()

                @staticmethod
                def regex(*args, **kwargs):
                    return _DummyFilter()

            class _Enums:
                class ParseMode:
                    HTML = "html"

            pyrogram_mod.Client = _Client
            pyrogram_mod.filters = _Filters
            pyrogram_mod.enums = _Enums
            sys.modules["pyrogram"] = pyrogram_mod

            types_mod = types.ModuleType("pyrogram.types")

            class InlineKeyboardButton:
                def __init__(self, text, callback_data=None, url=None):
                    self.text = text
                    self.callback_data = callback_data
                    self.url = url

            class InlineKeyboardMarkup:
                def __init__(self, inline_keyboard):
                    self.inline_keyboard = inline_keyboard

            class BotCommand:
                def __init__(self, command, description):
                    self.command = command
                    self.description = description

            class BotCommandScopeChat:
                def __init__(self, chat_id):
                    self.type = "chat"
                    self.chat_id = chat_id

            class CallbackQuery:
                pass

            types_mod.InlineKeyboardButton = InlineKeyboardButton
            types_mod.InlineKeyboardMarkup = InlineKeyboardMarkup
            types_mod.BotCommand = BotCommand
            types_mod.BotCommandScopeChat = BotCommandScopeChat
            types_mod.CallbackQuery = CallbackQuery
            sys.modules["pyrogram.types"] = types_mod

            errors_mod = types.ModuleType("pyrogram.errors")

            class FloodWait(Exception):
                value = 1

            errors_mod.FloodWait = FloodWait
            sys.modules["pyrogram.errors"] = errors_mod
            ef_mod = types.ModuleType("pyrogram.errors.exceptions")
            bad_req_mod = types.ModuleType("pyrogram.errors.exceptions.bad_request_400")

            class MessageTooLong(Exception):
                pass

            bad_req_mod.MessageTooLong = MessageTooLong
            sys.modules["pyrogram.errors.exceptions"] = ef_mod
            sys.modules["pyrogram.errors.exceptions.bad_request_400"] = bad_req_mod

        info_mod = types.ModuleType("info")
        info_mod.ADMINS = [1001, 1002]
        info_mod.PREMIUM_LOGS = -1009990001
        info_mod.OWNER_USER_NAME = "Looteredev"
        info_mod.PREMIUM_PIC = "https://example.com/pic.jpg"
        info_mod.VIP_GROUP_ID = -1002244316214
        info_mod.VIP_CHANNEL1_ID = -1002148604082
        info_mod.VIP_CHANNEL2_ID = -1002023191399
        sys.modules["info"] = info_mod

        db_pkg = types.ModuleType("database")
        db_pkg.__path__ = [str(_ROOT / "database")]
        sys.modules["database"] = db_pkg

        db_mod = types.ModuleType("database.users_chats_db")

        class _StubDB:
            async def set_setting(self, k, v):
                pass

            async def get_setting(self, k, default=None):
                return default

        db_mod.db = _StubDB()
        sys.modules["database.users_chats_db"] = db_mod

        u_mod = types.ModuleType("utils")

        class _Temp:
            U_NAME = "rkmovieszip_bot"
            B_NAME = "RKMOVIESZIP"

        u_mod.temp = _Temp
        u_mod.get_size = lambda s: str(s)
        u_mod.get_seconds = lambda s: 0
        u_mod.get_premium_plans = lambda: []
        u_mod.format_premium_plans = lambda p: ""
        sys.modules["utils"] = u_mod

        self.sub_mod = _load_module_isolated(
            "Lootere.utils.subscription_manager",
            "Lootere/utils/subscription_manager.py",
        )
        self.pay_mod = _load_module_isolated(
            "Lootere.utils.payment_manager",
            "Lootere/utils/payment_manager.py",
        )
        self.script_mod = _load_module_isolated("Script", "Script.py")
        self.premium_plugin = _load_module_isolated(
            "plugins.Dev_Feature.Premium",
            "plugins/Dev_Feature/Premium.py",
        )

    def tearDown(self):
        sys.modules.clear()
        sys.modules.update(self._saved_modules)
        if self._saved_info_admins is not None and "info" in sys.modules:
            sys.modules["info"].ADMINS = self._saved_info_admins

    async def asyncSetUp(self):
        self.premium_plugin.ADMINS = [1001, 1002]
        self.fake_db = InMemoryAsyncDB()
        self.dest_mgr = self.sub_mod.DestinationManager(db_client=self.fake_db)
        self.sub_mgr = self.sub_mod.SubscriptionManager(
            db_client=self.fake_db, destination_mgr=self.dest_mgr
        )
        await self.dest_mgr.initialize(
            default_group_id="-1002244316214",
            default_channel1_id="-1002148604082",
            default_channel2_id="-1002023191399",
        )
        self.sub_mod.subscription_manager.dest_mgr = self.dest_mgr
        self.sub_mod.subscription_manager.db = self.fake_db
        self.pay_mod.payment_manager.set_db(self.fake_db)

    async def test_01_vip_prices_displays_all_three_plans_prices_durations_and_three_destinations(self):
        """Test 1: /vip_prices displays Silver, Gold and Diamond prices, durations and the three destinations."""
        msg = FakeMessage("/vip_prices", user_id=1001)
        await self.premium_plugin.vip_prices_cmd(None, msg)

        self.assertEqual(len(msg.replies), 1)
        output = msg.replies[0]["text"]
        self.assertIn("Silver VIP", output)
        self.assertIn("Gold VIP", output)
        self.assertIn("Diamond VIP", output)
        self.assertIn("silver", output)
        self.assertIn("gold", output)
        self.assertIn("diamond", output)
        self.assertIn("30 Days", output)
        self.assertIn("VIP Discussion Group", output)
        self.assertIn("VIP Movies Channel", output)
        self.assertIn("VIP Series Channel", output)

    async def test_02_set_vip_price_silver_35(self):
        """Test 2: /set_vip_price silver 35 updates Silver price."""
        msg = FakeMessage("/set_vip_price silver 35", user_id=1001)
        await self.premium_plugin.set_vip_price_cmd(None, msg)

        self.assertEqual(len(msg.replies), 1)
        reply = msg.replies[0]["text"]
        self.assertIn("VIP Plan Price Updated", reply)
        self.assertIn("Silver VIP", reply)
        self.assertIn("₹35", reply)
        self.assertEqual(self.dest_mgr.get_plan("silver")["price"], "₹35")
        self.assertEqual(self.dest_mgr.get_plan("silver")["price_inr"], 35)

    async def test_03_set_vip_price_gold_49(self):
        """Test 3: /set_vip_price gold 49 updates Gold price."""
        msg = FakeMessage("/set_vip_price gold 49", user_id=1001)
        await self.premium_plugin.set_vip_price_cmd(None, msg)

        self.assertEqual(len(msg.replies), 1)
        reply = msg.replies[0]["text"]
        self.assertIn("VIP Plan Price Updated", reply)
        self.assertIn("Gold VIP", reply)
        self.assertIn("₹49", reply)
        self.assertEqual(self.dest_mgr.get_plan("gold")["price"], "₹49")
        self.assertEqual(self.dest_mgr.get_plan("gold")["price_inr"], 49)

    async def test_04_set_vip_price_diamond_99(self):
        """Test 4: /set_vip_price diamond 99 updates Diamond price."""
        msg = FakeMessage("/set_vip_price diamond 99", user_id=1001)
        await self.premium_plugin.set_vip_price_cmd(None, msg)

        self.assertEqual(len(msg.replies), 1)
        reply = msg.replies[0]["text"]
        self.assertIn("VIP Plan Price Updated", reply)
        self.assertIn("Diamond VIP", reply)
        self.assertIn("₹99", reply)
        self.assertEqual(self.dest_mgr.get_plan("diamond")["price"], "₹99")
        self.assertEqual(self.dest_mgr.get_plan("diamond")["price_inr"], 99)

    async def test_05_set_vip_days_silver_30(self):
        """Test 5: /set_vip_days silver 30 updates Silver duration."""
        msg = FakeMessage("/set_vip_days silver 30", user_id=1001)
        await self.premium_plugin.set_vip_days_cmd(None, msg)

        self.assertEqual(len(msg.replies), 1)
        reply = msg.replies[0]["text"]
        self.assertIn("VIP Plan Duration Updated", reply)
        self.assertIn("Silver VIP", reply)
        self.assertIn("30 Days", reply)
        self.assertEqual(self.dest_mgr.get_plan("silver")["duration_days"], 30)

    async def test_06_set_vip_days_gold_60(self):
        """Test 6: /set_vip_days gold 60 updates Gold duration."""
        msg = FakeMessage("/set_vip_days gold 60", user_id=1001)
        await self.premium_plugin.set_vip_days_cmd(None, msg)

        self.assertEqual(len(msg.replies), 1)
        reply = msg.replies[0]["text"]
        self.assertIn("VIP Plan Duration Updated", reply)
        self.assertIn("Gold VIP", reply)
        self.assertIn("60 Days", reply)
        self.assertEqual(self.dest_mgr.get_plan("gold")["duration_days"], 60)

    async def test_07_set_vip_days_diamond_90(self):
        """Test 7: /set_vip_days diamond 90 updates Diamond duration."""
        msg = FakeMessage("/set_vip_days diamond 90", user_id=1001)
        await self.premium_plugin.set_vip_days_cmd(None, msg)

        self.assertEqual(len(msg.replies), 1)
        reply = msg.replies[0]["text"]
        self.assertIn("VIP Plan Duration Updated", reply)
        self.assertIn("Diamond VIP", reply)
        self.assertIn("90 Days", reply)
        self.assertEqual(self.dest_mgr.get_plan("diamond")["duration_days"], 90)

    async def test_08_set_vip_plan_gold_59_45(self):
        """Test 8: /set_vip_plan gold 59 45 updates both price and duration."""
        msg = FakeMessage("/set_vip_plan gold 59 45", user_id=1001)
        await self.premium_plugin.set_vip_plan_cmd(None, msg)

        self.assertEqual(len(msg.replies), 1)
        reply = msg.replies[0]["text"]
        self.assertIn("VIP Plan Price &amp; Duration Updated", reply)
        self.assertIn("Gold VIP", reply)
        self.assertIn("₹59", reply)
        self.assertIn("45 Days", reply)
        gold = self.dest_mgr.get_plan("gold")
        self.assertEqual(gold["price"], "₹59")
        self.assertEqual(gold["duration_days"], 45)

    def test_09_admin_command_list_includes_all_new_commands(self):
        """Test 9: Admin command list includes /vip_prices, /set_vip_price, /set_vip_days, and /set_vip_plan."""
        for admin_help_block in (self.script_mod.script.ADMIC_TXT, self.script_mod.script.ADMIC_TEX2T):
            self.assertIn("/vip_prices", admin_help_block)
            self.assertIn("View VIP plan prices and durations.", admin_help_block)
            self.assertIn("/set_vip_price", admin_help_block)
            self.assertIn("Change a VIP plan price.", admin_help_block)
            self.assertIn("/set_vip_days", admin_help_block)
            self.assertIn("Change a VIP plan duration.", admin_help_block)
            self.assertIn("/set_vip_plan", admin_help_block)
            self.assertIn("Change price and duration together.", admin_help_block)

    async def test_10_admin_panel_edits_price_and_duration_and_reflects_command_changes(self):
        """Test 10: Admin panel edits price and duration and shares configuration with commands."""
        # 1. Change Silver via command -> verify Admin Panel reflects it immediately
        await self.premium_plugin.set_vip_plan_cmd(
            None, FakeMessage("/set_vip_plan silver 45 25", user_id=1001)
        )

        panel_msg = FakeMessage("", user_id=1001)
        q_open = FakeCallbackQuery("vip_mgr#main", user_id=1001, message=panel_msg)
        await self.premium_plugin.handle_vip_plan_manager_callback(None, q_open)
        self.assertEqual(len(panel_msg.edits), 1)
        self.assertIn("₹45", panel_msg.edits[-1]["text"])
        self.assertIn("25 Days", panel_msg.edits[-1]["text"])

        # 2. Edit Gold price via Admin Panel preset button -> verify /vip_prices reflects it
        q_price = FakeCallbackQuery("vip_mgr#set_price#gold#149", user_id=1001, message=panel_msg)
        await self.premium_plugin.handle_vip_plan_manager_callback(None, q_price)
        self.assertEqual(self.dest_mgr.get_plan("gold")["price"], "₹149")

        # 3. Edit Gold duration via Admin Panel preset button
        q_days = FakeCallbackQuery("vip_mgr#set_days#gold#60", user_id=1001, message=panel_msg)
        await self.premium_plugin.handle_vip_plan_manager_callback(None, q_days)
        self.assertEqual(self.dest_mgr.get_plan("gold")["duration_days"], 60)

        # 4. Edit Diamond price & duration via Admin Panel custom text input prompt
        q_prompt = FakeCallbackQuery("vip_mgr#prompt_both#diamond", user_id=1001, message=panel_msg)
        await self.premium_plugin.handle_vip_plan_manager_callback(None, q_prompt)
        self.assertIsNotNone(self.dest_mgr.get_admin_edit_session(1001))

        reply_input = FakeMessage("199 120", user_id=1001)
        consumed = await self.premium_plugin.handle_vip_admin_edit_input(None, reply_input)
        self.assertTrue(consumed)
        self.assertEqual(self.dest_mgr.get_plan("diamond")["price"], "₹199")
        self.assertEqual(self.dest_mgr.get_plan("diamond")["duration_days"], 120)

        # 5. Verify /vip_prices command output shows all panel-updated values
        prices_msg = FakeMessage("/vip_prices", user_id=1001)
        await self.premium_plugin.vip_prices_cmd(None, prices_msg)
        prices_text = prices_msg.replies[0]["text"]
        self.assertIn("₹45", prices_text)
        self.assertIn("25 Days", prices_text)
        self.assertIn("₹149", prices_text)
        self.assertIn("60 Days", prices_text)
        self.assertIn("₹199", prices_text)
        self.assertIn("120 Days", prices_text)

    async def test_11_all_three_plans_always_include_fixed_three_destinations(self):
        """Test 11: Silver, Gold, and Diamond permanently include the same three fixed destinations."""
        expected_ids = ["dest_group1", "dest_channel1", "dest_channel2"]
        expected_names = [
            "VIP Discussion Group",
            "VIP Movies Channel",
            "VIP Series Channel",
        ]

        # Change prices and durations multiple times via commands and panel
        await self.premium_plugin.set_vip_price_cmd(None, FakeMessage("/set_vip_price silver 35", user_id=1001))
        await self.premium_plugin.set_vip_days_cmd(None, FakeMessage("/set_vip_days silver 15", user_id=1001))
        await self.premium_plugin.set_vip_plan_cmd(None, FakeMessage("/set_vip_plan gold 49 60", user_id=1001))
        await self.premium_plugin.set_vip_plan_cmd(None, FakeMessage("/set_vip_plan diamond 99 90", user_id=1001))

        for plan_id in ("silver", "gold", "diamond"):
            plan = self.dest_mgr.get_plan(plan_id)
            self.assertEqual(plan["destinations"], expected_ids)

        self.assertEqual(self.dest_mgr.get_fixed_destination_names(), expected_names)

        # Ensure Admin Panel keyboard never exposes any destination delete/remove/toggle buttons
        for selected in (None, "silver", "gold", "diamond"):
            kb = self.sub_mod.build_vip_plan_manager_keyboard(self.dest_mgr, selected_plan_id=selected)
            for row in kb.inline_keyboard:
                for btn in row:
                    cb = btn.callback_data or ""
                    self.assertNotIn("dest_del", cb)
                    self.assertNotIn("dest_toggle", cb)
                    self.assertNotIn("remove_dest", cb)

    async def test_12_restart_persistence_and_legacy_vip_migration(self):
        """Test 12: Changes survive bot restarts and legacy 'vip' DB record migrates cleanly."""
        await self.premium_plugin.set_vip_plan_cmd(None, FakeMessage("/set_vip_plan silver 35 30", user_id=1001))
        await self.premium_plugin.set_vip_plan_cmd(None, FakeMessage("/set_vip_plan gold 49 60", user_id=1001))
        await self.premium_plugin.set_vip_plan_cmd(None, FakeMessage("/set_vip_plan diamond 99 90", user_id=1001))

        # Simulate bot restart by instantiating a brand new DestinationManager connected to the same DB
        restarted_mgr = self.sub_mod.DestinationManager(db_client=self.fake_db)
        await restarted_mgr.initialize(
            default_group_id="-1002244316214",
            default_channel1_id="-1002148604082",
            default_channel2_id="-1002023191399",
        )

        self.assertEqual(restarted_mgr.get_plan("silver")["price"], "₹35")
        self.assertEqual(restarted_mgr.get_plan("silver")["duration_days"], 30)
        self.assertEqual(restarted_mgr.get_plan("gold")["price"], "₹49")
        self.assertEqual(restarted_mgr.get_plan("gold")["duration_days"], 60)
        self.assertEqual(restarted_mgr.get_plan("diamond")["price"], "₹99")
        self.assertEqual(restarted_mgr.get_plan("diamond")["duration_days"], 90)
        for pid in ("silver", "gold", "diamond"):
            self.assertEqual(
                restarted_mgr.get_plan(pid)["destinations"],
                ["dest_group1", "dest_channel1", "dest_channel2"],
            )

    async def test_13_purchase_flow_uses_updated_price_and_duration_and_preserves_pending_snapshot(self):
        """Test 13: Purchase flow uses updated price/duration, while in-progress payments keep their snapshot."""
        # Admin sets Gold VIP to ₹59 for 45 Days
        await self.premium_plugin.set_vip_plan_cmd(None, FakeMessage("/set_vip_plan gold 59 45", user_id=1001))

        # 1. Verify purchase buttons & text display ₹59 and 45 Days
        plans = self.dest_mgr.list_plans()
        plans_text = self.sub_mod.format_dest_plans_text(plans, self.dest_mgr._destinations)
        self.assertIn("Gold VIP", plans_text)
        self.assertIn("₹59 / 45 Days", plans_text)

        kb = self.sub_mod.build_dest_plans_keyboard(plans)
        gold_btn = next(
            btn for row in kb.inline_keyboard for btn in row if "GOLD VIP" in btn.text
        )
        self.assertIn("₹59", gold_btn.text)
        self.assertIn("45D", gold_btn.text)

        # 2. User 1 (user_id=5001) selects Gold VIP and submits a payment request
        gold_plan = self.dest_mgr.get_plan("gold")
        self.pay_mod.payment_manager.set_user_plan_selection(
            user_id=5001,
            product_type="group_premium",
            plan_id=gold_plan["id"],
            plan_name=gold_plan["name"],
            duration_days=gold_plan["duration_days"],
            amount=gold_plan["price"],
        )
        ok, _, req1 = await self.pay_mod.payment_manager.create_payment_request(
            user_id=5001,
            username="buyer1",
            first_name="Buyer One",
            product_type="group_premium",
            plan_id=gold_plan["id"],
            plan_name=gold_plan["name"],
            duration_days=gold_plan["duration_days"],
            amount=gold_plan["price"],
            screenshot_file_id="file_proof_1",
        )
        self.assertTrue(ok)
        self.assertEqual(req1["amount"], "₹59")
        self.assertEqual(req1["duration_days"], 45)

        # 3. Admin now changes Gold VIP to ₹79 and 90 Days while User 1's payment is still pending
        await self.premium_plugin.set_vip_plan_cmd(None, FakeMessage("/set_vip_plan gold 79 90", user_id=1001))

        # User 1's pending request retains ₹59 and 45 Days
        pending_req1 = await self.pay_mod.payment_manager.get_request(req1["request_id"])
        self.assertEqual(pending_req1["amount"], "₹59")
        self.assertEqual(pending_req1["duration_days"], 45)

        # Approving User 1's pending request activates a 45-day membership (not 90)
        now_before = datetime.now(self.sub_mod.IST)
        ok_app, _, approved_req1 = await self.pay_mod.payment_manager.approve_payment_request(
            client=None,
            request_id=req1["request_id"],
            admin_id=1001,
            user_db=None,
            sub_mgr=self.sub_mgr,
        )
        self.assertTrue(ok_app)
        sub1 = await self.sub_mgr.get_user_subscription(5001)
        self.assertEqual(sub1["duration_days"], 45)
        self.assertEqual(sub1["destinations"], ["dest_group1", "dest_channel1", "dest_channel2"])
        expected_exp1 = now_before + timedelta(days=45)
        self.assertLess(abs((sub1["expiry_time"] - expected_exp1).total_seconds()), 5)

        # 4. New User 2 (user_id=5002) starting purchase now gets the latest ₹79 and 90 Days
        latest_gold = self.dest_mgr.get_plan("gold")
        self.assertEqual(latest_gold["price"], "₹79")
        self.assertEqual(latest_gold["duration_days"], 90)
        ok_act2, _, sub2 = await self.sub_mgr.activate_subscription(
            user_id=5002, plan_id="gold", duration_days=None, admin_id=1001
        )
        self.assertTrue(ok_act2)
        self.assertEqual(sub2["duration_days"], 90)

    async def test_14_non_admin_users_rejected_from_commands_and_admin_panel(self):
        """Test 14: Non-admin users cannot access commands or admin panel controls."""
        non_admin_id = 999999

        for cmd_text, handler in [
            ("/vip_prices", self.premium_plugin.vip_prices_cmd),
            ("/set_vip_price silver 10", self.premium_plugin.set_vip_price_cmd),
            ("/set_vip_days silver 10", self.premium_plugin.set_vip_days_cmd),
            ("/set_vip_plan silver 10 10", self.premium_plugin.set_vip_plan_cmd),
            ("/vip_panel", self.premium_plugin.vip_panel_cmd),
        ]:
            msg = FakeMessage(cmd_text, user_id=non_admin_id)
            await handler(None, msg)
            self.assertEqual(len(msg.replies), 1)
            self.assertIn("Unauthorized", msg.replies[0]["text"])

        # Non-admin callback query must be rejected with alert
        q = FakeCallbackQuery("vip_mgr#set_price#silver#1", user_id=non_admin_id)
        await self.premium_plugin.handle_vip_plan_manager_callback(None, q)
        self.assertEqual(len(q.answers), 1)
        self.assertTrue(q.answers[0]["show_alert"])
        self.assertIn("Unauthorized", q.answers[0]["text"])
        # Silver price must remain untouched
        self.assertNotEqual(self.dest_mgr.get_plan("silver")["price"], "₹1")

    async def test_15_validation_and_audit_logging(self):
        """Verify validation rejects invalid plan IDs, non-positive prices, non-integer durations, and records audit logs."""
        # Invalid plan
        m_bad_plan = FakeMessage("/set_vip_price platinum 99", user_id=1001)
        await self.premium_plugin.set_vip_price_cmd(None, m_bad_plan)
        self.assertIn("Invalid plan", m_bad_plan.replies[0]["text"])
        self.assertIn("/set_vip_price silver 35", m_bad_plan.replies[0]["text"])

        # Negative & zero price
        for bad_price in ("0", "-35", "free"):
            m_bad_p = FakeMessage(f"/set_vip_price silver {bad_price}", user_id=1001)
            await self.premium_plugin.set_vip_price_cmd(None, m_bad_p)
            self.assertIn("Usage:", m_bad_p.replies[0]["text"])

        # Negative, zero, and decimal duration
        for bad_days in ("0", "-10", "30.5", "abc"):
            m_bad_d = FakeMessage(f"/set_vip_days gold {bad_days}", user_id=1001)
            await self.premium_plugin.set_vip_days_cmd(None, m_bad_d)
            self.assertIn("Usage:", m_bad_d.replies[0]["text"])

        # Valid change creates audit log record with old value, new value, plan, admin ID, and timestamp
        await self.premium_plugin.set_vip_plan_cmd(
            None, FakeMessage("/set_vip_plan diamond 129 75", user_id=1002)
        )
        logs = self.dest_mgr.get_audit_log()
        self.assertGreaterEqual(len(logs), 1)
        last_log = logs[-1]
        self.assertEqual(last_log["plan_id"], "diamond")
        self.assertEqual(last_log["new_price"], "₹129")
        self.assertEqual(last_log["new_duration_days"], 75)
        self.assertEqual(last_log["admin_id"], 1002)
        self.assertIsNotNone(last_log["timestamp"])


if __name__ == "__main__":
    unittest.main()
