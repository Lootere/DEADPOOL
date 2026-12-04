import asyncio
import importlib.util
import unittest
from datetime import datetime, timedelta
from pathlib import Path

# Load subscription_manager directly
_sm_path = Path(__file__).resolve().parent.parent / "Lootere" / "utils" / "subscription_manager.py"
_sm_spec = importlib.util.spec_from_file_location("subscription_manager", _sm_path)
_sm_mod = importlib.util.module_from_spec(_sm_spec)
_sm_spec.loader.exec_module(_sm_mod)

IST = _sm_mod.IST
SubscriptionManager = _sm_mod.SubscriptionManager
DestinationManager = _sm_mod.DestinationManager
FIXED_VIP_DESTINATIONS = _sm_mod.FIXED_VIP_DESTINATIONS
build_vip_expiry_renewal_keyboard = _sm_mod.build_vip_expiry_renewal_keyboard
parse_vip_renewal_callback = _sm_mod.parse_vip_renewal_callback

# Load payment_manager directly
_pm_path = Path(__file__).resolve().parent.parent / "Lootere" / "utils" / "payment_manager.py"
_pm_spec = importlib.util.spec_from_file_location("payment_manager", _pm_path)
_pm_mod = importlib.util.module_from_spec(_pm_spec)
_pm_spec.loader.exec_module(_pm_mod)

PaymentManager = _pm_mod.PaymentManager
build_user_payment_instructions_keyboard = _pm_mod.build_user_payment_instructions_keyboard


class MockUpdateResult:
    def __init__(self, modified_count=1):
        self.modified_count = modified_count


class MockAsyncCursor:
    def __init__(self, items):
        self._items = list(items)
        self._idx = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._idx >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._idx]
        self._idx += 1
        return item


class MockCollection:
    def __init__(self, key_field="user_id"):
        self.key_field = key_field
        self.docs = {}

    async def update_one(self, filter_q, update_q, upsert=False):
        key = filter_q.get(self.key_field)
        existing = self.docs.get(key)
        if "status" in filter_q and existing and existing.get("status") != filter_q["status"]:
            return MockUpdateResult(0)
        if existing is None:
            if not upsert:
                return MockUpdateResult(0)
            existing = dict(filter_q)
        if "$set" in update_q:
            existing.update(update_q["$set"])
        self.docs[key] = dict(existing)
        return MockUpdateResult(1)

    async def find_one(self, filter_q):
        for doc in self.docs.values():
            matched = True
            for k, v in filter_q.items():
                if doc.get(k) != v:
                    matched = False
                    break
            if matched:
                return dict(doc)
        return None

    def find(self, filter_q=None):
        filter_q = filter_q or {}
        results = []
        for doc in self.docs.values():
            matched = True
            for k, v in filter_q.items():
                if doc.get(k) != v:
                    matched = False
                    break
            if matched:
                results.append(dict(doc))
        return MockAsyncCursor(results)

    async def delete_one(self, filter_q):
        key = filter_q.get(self.key_field)
        self.docs.pop(key, None)


class MockDB:
    def __init__(self):
        self.collections = {
            "destination_settings": MockCollection(key_field="_id"),
            "destination_subs": MockCollection(key_field="user_id"),
            "payment_plan_selections": MockCollection(key_field="user_id"),
            "payment_requests": MockCollection(key_field="request_id"),
        }

    def __getitem__(self, name):
        if name not in self.collections:
            self.collections[name] = MockCollection()
        return self.collections[name]


class MockInviteObj:
    def __init__(self, invite_link):
        self.invite_link = invite_link


class MockTelegramClient:
    def __init__(self):
        self.sent_messages = []
        self.banned = []
        self.unbanned = []
        self.revoked_links = []
        self.created_links = []
        self._counter = 0

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent_messages.append({
            "chat_id": chat_id,
            "text": text,
            "reply_markup": reply_markup,
        })

    async def ban_chat_member(self, chat_id, user_id):
        self.banned.append((chat_id, user_id))

    async def unban_chat_member(self, chat_id, user_id):
        self.unbanned.append((chat_id, user_id))

    async def revoke_chat_invite_link(self, chat_id, url):
        self.revoked_links.append((chat_id, url))

    async def create_chat_invite_link(self, chat_id, name="", member_limit=1):
        self._counter += 1
        link = f"https://t.me/+vip_invite_{chat_id}_{name}_{self._counter}"
        self.created_links.append({
            "chat_id": chat_id,
            "name": name,
            "member_limit": member_limit,
            "invite_link": link,
        })
        return MockInviteObj(link)


class MockBotPremiumUserDB:
    def __init__(self):
        self.users = {}

    async def get_user(self, user_id):
        return self.users.get(int(user_id))

    async def update_user(self, data):
        self.users[int(data["id"])] = dict(data)


class TestVipExpiryRenewalButtons(unittest.TestCase):
    def setUp(self):
        self.db = MockDB()
        self.sub_mgr = SubscriptionManager(db_client=self.db)
        self.sub_mgr.dest_mgr._seed_default_destinations_and_plans(
            default_group_id=-1001111111,
            default_channel1_id=-1002222222,
            default_channel2_id=-1003333333,
        )
        asyncio.run(self.sub_mgr.dest_mgr.set_plan_price("silver", "35", admin_id=1))
        asyncio.run(self.sub_mgr.dest_mgr.set_plan_price("gold", "49", admin_id=1))
        asyncio.run(self.sub_mgr.dest_mgr.set_plan_price("diamond", "99", admin_id=1))
        self.pay_mgr = PaymentManager(db_client=self.db)
        self.client = MockTelegramClient()
        self.user_db = MockBotPremiumUserDB()

    def _extract_buttons(self, reply_markup):
        self.assertIsNotNone(reply_markup, "Notification must include renewal reply_markup")
        rows = reply_markup.inline_keyboard
        self.assertEqual(len(rows), 3, "Must display 3 separate inline buttons in a vertical layout")
        for r in rows:
            self.assertEqual(len(r), 1, "Each row must contain 1 button in vertical layout")
        return [r[0] for r in rows]

    def test_1_one_day_reminder_includes_three_renewal_buttons(self):
        """Stage A: 1-day before expiry reminder includes RENEW SILVER, RENEW GOLD, RENEW DIAMOND buttons."""
        async def _run():
            uid = 501001
            await self.sub_mgr.activate_subscription(uid, "silver", 30, admin_id=1)
            self.sub_mgr._subscriptions[uid]["expiry_time"] = datetime.now(IST) + timedelta(hours=20)
            await self.db["destination_subs"].update_one(
                {"user_id": uid},
                {"$set": self.sub_mgr._subscriptions[uid]},
                upsert=True,
            )

            stats = await self.sub_mgr.reconcile_expiries_and_reminders(self.client)
            self.assertEqual(stats["reminders_sent"], 1)
            self.assertEqual(len(self.client.sent_messages), 1)

            msg = self.client.sent_messages[0]
            self.assertEqual(msg["chat_id"], uid)
            self.assertIn("VIP Membership Reminder", msg["text"])

            btns = self._extract_buttons(msg["reply_markup"])
            self.assertEqual(btns[0].text, "RENEW SILVER – ₹35")
            self.assertEqual(btns[1].text, "RENEW GOLD – ₹49")
            self.assertEqual(btns[2].text, "RENEW DIAMOND – ₹99")
            self.assertEqual(btns[0].callback_data, f"vip_renew_plan#silver#{uid}")
            self.assertEqual(btns[1].callback_data, f"vip_renew_plan#gold#{uid}")
            self.assertEqual(btns[2].callback_data, f"vip_renew_plan#diamond#{uid}")

        asyncio.run(_run())

    def test_2_expiry_day_alert_includes_three_renewal_buttons(self):
        """Stage B: Expiry-day alert includes RENEW SILVER, RENEW GOLD, RENEW DIAMOND buttons."""
        async def _run():
            uid = 501002
            await self.sub_mgr.activate_subscription(uid, "gold", 30, admin_id=1)
            self.sub_mgr._subscriptions[uid]["expiry_time"] = datetime.now(IST) + timedelta(hours=5)
            await self.db["destination_subs"].update_one(
                {"user_id": uid},
                {"$set": self.sub_mgr._subscriptions[uid]},
                upsert=True,
            )

            stats = await self.sub_mgr.reconcile_expiries_and_reminders(self.client)
            self.assertEqual(stats["reminders_sent"], 1)
            self.assertEqual(len(self.client.sent_messages), 1)

            msg = self.client.sent_messages[0]
            self.assertEqual(msg["chat_id"], uid)
            self.assertIn("VIP Membership Expiry Alert", msg["text"])

            btns = self._extract_buttons(msg["reply_markup"])
            self.assertEqual(btns[0].text, "RENEW SILVER – ₹35")
            self.assertEqual(btns[1].text, "RENEW GOLD – ₹49")
            self.assertEqual(btns[2].text, "RENEW DIAMOND – ₹99")

        asyncio.run(_run())

    def test_3_post_removal_notification_includes_three_renewal_buttons(self):
        """Stage C: Post-removal expired notice kicks from 3 destinations, revokes links, and attaches 3 buttons."""
        async def _run():
            uid = 501003
            await self.sub_mgr.activate_subscription(uid, "diamond", 30, admin_id=1)
            await self.sub_mgr.generate_user_invites(self.client, uid)
            self.sub_mgr._subscriptions[uid]["expiry_time"] = datetime.now(IST) - timedelta(minutes=5)
            await self.db["destination_subs"].update_one(
                {"user_id": uid},
                {"$set": self.sub_mgr._subscriptions[uid]},
                upsert=True,
            )

            stats = await self.sub_mgr.reconcile_expiries_and_reminders(self.client)
            self.assertEqual(stats["expiries_processed"], 1)
            self.assertEqual(len(self.client.banned), 3)
            self.assertEqual(len(self.client.unbanned), 3)
            self.assertEqual(len(self.client.revoked_links), 3)
            self.assertEqual(len(self.client.sent_messages), 1)

            msg = self.client.sent_messages[0]
            self.assertEqual(msg["chat_id"], uid)
            self.assertIn("VIP Membership Expired", msg["text"])

            btns = self._extract_buttons(msg["reply_markup"])
            self.assertEqual(btns[0].text, "RENEW SILVER – ₹35")
            self.assertEqual(btns[1].text, "RENEW GOLD – ₹49")
            self.assertEqual(btns[2].text, "RENEW DIAMOND – ₹99")

            sub = await self.sub_mgr.get_user_subscription(uid)
            self.assertEqual(sub["status"], "expired")
            self.assertEqual(sub["active_invite_links"], {})

        asyncio.run(_run())

    def test_4_dynamic_plan_prices_and_durations_from_plan_manager(self):
        """Buttons and renewal flow dynamically reflect updated prices and durations from VIP Plan Manager."""
        async def _run():
            uid = 501004
            await self.sub_mgr.dest_mgr.set_plan_config("silver", price="55", duration_days=20, admin_id=1)
            await self.sub_mgr.dest_mgr.set_plan_config("gold", price="85", duration_days=45, admin_id=1)
            await self.sub_mgr.dest_mgr.set_plan_config("diamond", price="149", duration_days=90, admin_id=1)

            kb = build_vip_expiry_renewal_keyboard(self.sub_mgr.dest_mgr, user_id=uid)
            btns = self._extract_buttons(kb)
            self.assertEqual(btns[0].text, "RENEW SILVER – ₹55")
            self.assertEqual(btns[1].text, "RENEW GOLD – ₹85")
            self.assertEqual(btns[2].text, "RENEW DIAMOND – ₹149")

            # Click Gold button and verify live price (₹85) and duration (45 days) are loaded
            ok, instr, sel = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=btns[1].callback_data,
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(ok)
            self.assertEqual(sel["plan_id"], "gold")
            self.assertEqual(sel["amount"], "₹85")
            self.assertEqual(sel["duration_days"], 45)
            self.assertEqual(sel["destinations"], list(FIXED_VIP_DESTINATIONS))
            self.assertIn("₹85", instr)
            self.assertIn("45", instr)

        asyncio.run(_run())

    def test_5_renewal_button_click_starts_payment_proof_flow(self):
        """Clicking a renewal button creates a renewal selection and returns payment instructions & keyboard."""
        async def _run():
            uid = 501005
            kb = build_vip_expiry_renewal_keyboard(self.sub_mgr.dest_mgr, user_id=uid)
            diamond_btn = self._extract_buttons(kb)[2]

            ok, instr, sel = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=diamond_btn.callback_data,
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(ok)
            self.assertIsNotNone(sel)
            self.assertEqual(sel["product_type"], "group_premium")
            self.assertEqual(sel["plan_id"], "diamond")
            self.assertEqual(sel["plan_name"], "Diamond VIP")
            self.assertEqual(sel["amount"], "₹99")
            self.assertTrue(sel["is_renewal"])
            self.assertIn("COMMUNITY VIP", instr)
            self.assertIn("Diamond VIP", instr)

            pay_kb = build_user_payment_instructions_keyboard("group_premium")
            cb_list = [btn.callback_data for row in pay_kb.inline_keyboard for btn in row]
            self.assertIn("qr_info", cb_list)
            self.assertIn("upi_info", cb_list)
            self.assertIn("premium_hub", cb_list)

        asyncio.run(_run())

    def test_6_no_direct_activation_without_admin_approval(self):
        """Clicking a renewal button or uploading proof must never directly activate or extend VIP."""
        async def _run():
            uid = 501006
            # User starts with no active subscription
            ok, _, _ = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=f"vip_renew_plan#silver#{uid}",
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(ok)
            self.assertIsNone(await self.sub_mgr.get_user_subscription(uid))

            # User uploads payment screenshot -> still pending, not active
            sel = await self.pay_mgr.get_user_plan_selection_async(uid)
            created, _, req = await self.pay_mgr.create_payment_request(
                user_id=uid,
                username="renew_user",
                first_name="Renew",
                product_type=sel["product_type"],
                plan_id=sel["plan_id"],
                plan_name=sel["plan_name"],
                duration_days=sel["duration_days"],
                amount=sel["amount"],
                screenshot_file_id="photo_file_123",
            )
            self.assertTrue(created)
            self.assertEqual(req["status"], "pending")
            self.assertIsNone(await self.sub_mgr.get_user_subscription(uid))

        asyncio.run(_run())

    def test_7_active_membership_renewal_extends_existing_expiry(self):
        """For an active member, renewal keeps existing access while pending and extends from existing expiry date."""
        async def _run():
            uid = 501007
            await self.sub_mgr.dest_mgr.set_plan_config("gold", price="49", duration_days=30, admin_id=1)
            await self.sub_mgr.activate_subscription(uid, "silver", 15, admin_id=1)
            sub_before = await self.sub_mgr.get_user_subscription(uid)
            original_expiry = sub_before["expiry_time"]

            # Simulate 1-day reminder flag having been set
            sub_before["reminded_day_before"] = True

            # Click RENEW GOLD from reminder notification
            ok, _, sel = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=f"vip_renew_plan#gold#{uid}",
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(ok)

            # While payment is pending, existing membership remains active and unrevoked
            sub_pending = await self.sub_mgr.get_user_subscription(uid)
            self.assertEqual(sub_pending["status"], "active")
            self.assertEqual(sub_pending["expiry_time"], original_expiry)

            # Submit payment proof and approve
            created, _, req = await self.pay_mgr.create_payment_request(
                user_id=uid,
                username="active_member",
                first_name="Active",
                product_type=sel["product_type"],
                plan_id=sel["plan_id"],
                plan_name=sel["plan_name"],
                duration_days=sel["duration_days"],
                amount=sel["amount"],
                screenshot_file_id="proof_active_1",
            )
            self.assertTrue(created)

            app_ok, _, _ = await self.pay_mgr.approve_payment_request(
                client=self.client,
                request_id=req["request_id"],
                admin_id=999,
                user_db=self.user_db,
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(app_ok)

            sub_after = await self.sub_mgr.get_user_subscription(uid)
            self.assertEqual(sub_after["status"], "active")
            self.assertEqual(sub_after["plan_id"], "gold")
            self.assertFalse(sub_after["reminded_day_before"])
            self.assertFalse(sub_after["reminded_expiry_day"])
            expected_expiry = original_expiry + timedelta(days=30)
            self.assertAlmostEqual(
                sub_after["expiry_time"].timestamp(),
                expected_expiry.timestamp(),
                delta=2.0,
            )

        asyncio.run(_run())

    def test_8_expired_membership_renewal_restores_all_three_destinations(self):
        """For an expired/removed member, approval restores active status and delivers fresh invites for all 3 destinations."""
        async def _run():
            uid = 501008
            await self.sub_mgr.activate_subscription(uid, "silver", 15, admin_id=1)
            await self.sub_mgr.generate_user_invites(self.client, uid)

            # Expire and remove user
            self.sub_mgr._subscriptions[uid]["expiry_time"] = datetime.now(IST) - timedelta(hours=1)
            await self.db["destination_subs"].update_one(
                {"user_id": uid},
                {"$set": self.sub_mgr._subscriptions[uid]},
                upsert=True,
            )
            await self.sub_mgr.reconcile_expiries_and_reminders(self.client)
            expired_sub = await self.sub_mgr.get_user_subscription(uid)
            self.assertEqual(expired_sub["status"], "expired")

            # Click RENEW DIAMOND on the post-removal notification
            expired_msg = self.client.sent_messages[-1]
            diamond_btn = self._extract_buttons(expired_msg["reply_markup"])[2]

            ok, _, sel = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=diamond_btn.callback_data,
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(ok)

            created, _, req = await self.pay_mgr.create_payment_request(
                user_id=uid,
                username="expired_user",
                first_name="Restored",
                product_type=sel["product_type"],
                plan_id=sel["plan_id"],
                plan_name=sel["plan_name"],
                duration_days=sel["duration_days"],
                amount=sel["amount"],
                screenshot_file_id="proof_restore_1",
            )
            self.assertTrue(created)

            links_before_approval = len(self.client.created_links)
            app_ok, _, _ = await self.pay_mgr.approve_payment_request(
                client=self.client,
                request_id=req["request_id"],
                admin_id=999,
                user_db=self.user_db,
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(app_ok)

            restored_sub = await self.sub_mgr.get_user_subscription(uid)
            self.assertEqual(restored_sub["status"], "active")
            self.assertEqual(restored_sub["plan_id"], "diamond")
            self.assertEqual(restored_sub["destinations"], list(FIXED_VIP_DESTINATIONS))

            # 3 fresh single-use invite links generated for the 3 fixed destinations
            self.assertEqual(len(self.client.created_links) - links_before_approval, 3)
            for link_meta in self.client.created_links[-3:]:
                self.assertEqual(link_meta["member_limit"], 1)

            # Approval DM includes JOIN buttons for all 3 fixed destinations
            approval_dm = self.client.sent_messages[-1]
            self.assertEqual(approval_dm["chat_id"], uid)
            join_urls = [
                btn.url
                for row in approval_dm["reply_markup"].inline_keyboard
                for btn in row
                if getattr(btn, "url", None)
            ]
            self.assertEqual(len(join_urls), 3)

        asyncio.run(_run())

    def test_9_duplicate_click_and_security_validation_protection(self):
        """Prevents mismatched user clicks, invalid plan callbacks, duplicate pending payments, and double approvals."""
        async def _run():
            uid = 501009
            other_uid = 501999

            # 1. Mismatched user clicking someone else's renewal button
            ok, err, _ = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=other_uid,
                callback_data=f"vip_renew_plan#silver#{uid}",
                sub_mgr=self.sub_mgr,
            )
            self.assertFalse(ok)
            self.assertIn("another user", err)

            # 2. Invalid or outdated plan callback
            ok_bad, err_bad, _ = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=f"vip_renew_plan#platinum#{uid}",
                sub_mgr=self.sub_mgr,
            )
            self.assertFalse(ok_bad)
            self.assertIn("outdated or invalid", err_bad)

            # 3. Valid click followed by payment proof submission
            ok_valid, _, sel = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=f"vip_renew_plan#silver#{uid}",
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(ok_valid)

            created, _, req = await self.pay_mgr.create_payment_request(
                user_id=uid,
                username="dup_tester",
                first_name="Dup",
                product_type=sel["product_type"],
                plan_id=sel["plan_id"],
                plan_name=sel["plan_name"],
                duration_days=sel["duration_days"],
                amount=sel["amount"],
                screenshot_file_id="proof_dup_1",
            )
            self.assertTrue(created)

            # 4. Clicking renewal button again while payment is already pending is blocked
            ok_dup_click, err_dup_click, _ = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=f"vip_renew_plan#gold#{uid}",
                sub_mgr=self.sub_mgr,
            )
            self.assertFalse(ok_dup_click)
            self.assertIn("already have a pending payment request", err_dup_click)

            # 5. Admin approves once -> succeeds; second approval attempt -> blocked (no double extension)
            app1, _, _ = await self.pay_mgr.approve_payment_request(
                client=self.client,
                request_id=req["request_id"],
                admin_id=999,
                user_db=self.user_db,
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(app1)
            sub_after_first = await self.sub_mgr.get_user_subscription(uid)
            first_expiry = sub_after_first["expiry_time"]

            app2, err_app2, _ = await self.pay_mgr.approve_payment_request(
                client=self.client,
                request_id=req["request_id"],
                admin_id=999,
                user_db=self.user_db,
                sub_mgr=self.sub_mgr,
            )
            self.assertFalse(app2)
            self.assertIn("already APPROVED", err_app2)
            sub_after_second = await self.sub_mgr.get_user_subscription(uid)
            self.assertEqual(sub_after_second["expiry_time"], first_expiry)

        asyncio.run(_run())

    def test_10_restart_persistence_and_bot_premium_isolation(self):
        """Renewal plan selection and pending request survive bot restart; Bot Premium stays completely separate."""
        async def _run():
            uid = 501010
            # User clicks RENEW GOLD before bot restart
            ok, _, _ = await self.pay_mgr.initiate_vip_renewal_selection(
                clicking_user_id=uid,
                callback_data=f"vip_renew_plan#gold#{uid}",
                sub_mgr=self.sub_mgr,
            )
            self.assertTrue(ok)

            # Simulate bot restart: create fresh PaymentManager & SubscriptionManager connected to same DB
            restarted_sub_mgr = SubscriptionManager(db_client=self.db)
            restarted_pay_mgr = PaymentManager(db_client=self.db)
            self.assertIsNone(restarted_pay_mgr.get_user_plan_selection(uid))

            # Async lookup recovers persisted selection from MongoDB
            recovered_sel = await restarted_pay_mgr.get_user_plan_selection_async(uid)
            self.assertIsNotNone(recovered_sel)
            self.assertEqual(recovered_sel["plan_id"], "gold")
            self.assertEqual(recovered_sel["product_type"], "group_premium")
            self.assertTrue(recovered_sel["is_renewal"])

            # User uploads screenshot after restart
            created, _, req = await restarted_pay_mgr.create_payment_request(
                user_id=uid,
                username="restart_user",
                first_name="Restart",
                product_type=recovered_sel["product_type"],
                plan_id=recovered_sel["plan_id"],
                plan_name=recovered_sel["plan_name"],
                duration_days=recovered_sel["duration_days"],
                amount=recovered_sel["amount"],
                screenshot_file_id="proof_restart_1",
            )
            self.assertTrue(created)
            self.assertIsNone(await restarted_pay_mgr.get_user_plan_selection_async(uid))

            # Simulate second restart before admin approves
            final_pay_mgr = PaymentManager(db_client=self.db)
            app_ok, _, _ = await final_pay_mgr.approve_payment_request(
                client=self.client,
                request_id=req["request_id"],
                admin_id=999,
                user_db=self.user_db,
                sub_mgr=restarted_sub_mgr,
            )
            self.assertTrue(app_ok)

            vip_sub = await restarted_sub_mgr.get_user_subscription(uid)
            self.assertIsNotNone(vip_sub)
            self.assertEqual(vip_sub["status"], "active")
            self.assertEqual(vip_sub["plan_id"], "gold")

            # Bot Premium user DB remains completely untouched
            self.assertIsNone(await self.user_db.get_user(uid))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
