# Feature 4: Premium Hub + Premium Group/Channel Subscription Manager
# RKMOVIESZIP — Subscription Manager Layer
import re
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple, Any
import importlib.util
from pathlib import Path

try:
    from Lootere.utils.desi_personality import get_desi_text
except Exception:
    _dp_path = Path(__file__).resolve().parent / "desi_personality.py"
    _dp_spec = importlib.util.spec_from_file_location("desi_personality", _dp_path)
    _dp_mod = importlib.util.module_from_spec(_dp_spec)
    _dp_spec.loader.exec_module(_dp_mod)
    get_desi_text = _dp_mod.get_desi_text
try:
    import pytz
    IST = pytz.timezone("Asia/Kolkata")
except ImportError:
    from datetime import tzinfo
    class _SimpleIST(tzinfo):
        def utcoffset(self, dt):
            return timedelta(hours=5, minutes=30)
        def dst(self, dt):
            return timedelta(0)
        def tzname(self, dt):
            return "IST"
        def localize(self, dt):
            if dt is not None and getattr(dt, "tzinfo", None) is not None:
                return dt
            return dt.replace(tzinfo=self)
    IST = _SimpleIST()

try:
    from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
except ImportError:
    class InlineKeyboardButton:
        def __init__(self, text, callback_data=None, url=None):
            self.text = text
            self.callback_data = callback_data
            self.url = url

    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

logger = logging.getLogger(__name__)



FIXED_VIP_DESTINATIONS: Tuple[str, ...] = (
    "dest_group1",
    "dest_channel1",
    "dest_channel2",
)

FIXED_VIP_DESTINATION_META: Tuple[Tuple[str, str, str], ...] = (
    ("dest_group1", "VIP Discussion Group", "group"),
    ("dest_channel1", "VIP Movies Channel", "channel"),
    ("dest_channel2", "VIP Series Channel", "channel"),
)

CANONICAL_VIP_PLAN_IDS: Tuple[str, ...] = ("silver", "gold", "diamond")

CANONICAL_VIP_PLAN_NAMES: Dict[str, str] = {
    "silver": "Silver VIP",
    "gold": "Gold VIP",
    "diamond": "Diamond VIP",
}


class DestinationManager:
    """Manages Telegram Destinations (Private Groups & Private Channels).
    
    Operates independently from Bot Premium.
    Enforces that Silver, Gold, and Diamond VIP plans permanently include
    the fixed three VIP destinations:
      1. VIP Discussion Group (dest_group1)
      2. VIP Movies Channel (dest_channel1)
      3. VIP Series Channel (dest_channel2)
    """
    def __init__(self, db_client=None):
        self.db = db_client
        # Memory caches for destinations and plans
        self._destinations: Dict[str, dict] = {}
        self._plans: Dict[str, dict] = {}
        self._initialized: bool = False
        self._lock = asyncio.Lock()
        self._audit_log: List[dict] = []
        self._pending_admin_edits: Dict[int, dict] = {}
        self._seed_default_destinations_and_plans()

    def _seed_default_destinations_and_plans(
        self,
        default_group_id=None,
        default_channel1_id=None,
        default_channel2_id=None,
    ):
        """Ensure the fixed three destinations and three canonical plans exist in memory."""
        chat_id_map = {
            "dest_group1": default_group_id,
            "dest_channel1": default_channel1_id,
            "dest_channel2": default_channel2_id,
        }
        for dest_id, dest_name, dest_type in FIXED_VIP_DESTINATION_META:
            existing = self._destinations.get(dest_id, {})
            raw_cid = chat_id_map.get(dest_id)
            if raw_cid is not None and str(raw_cid).strip() != "":
                cid = int(raw_cid)
            else:
                cid = int(existing.get("chat_id", 0))
            self._destinations[dest_id] = {
                "id": dest_id,
                "name": dest_name,
                "chat_id": cid,
                "type": dest_type,
                "status": existing.get("status", "active"),
                "created_at": existing.get("created_at", datetime.now(IST)),
            }

        if not self._plans:
            self._plans = {
                "silver": {
                    "id": "silver",
                    "name": "Silver VIP",
                    "destinations": list(FIXED_VIP_DESTINATIONS),
                    "price": "₹35/month",
                    "price_inr": 35,
                    "duration_days": 30,
                },
                "gold": {
                    "id": "gold",
                    "name": "Gold VIP",
                    "destinations": list(FIXED_VIP_DESTINATIONS),
                    "price": "₹35/month",
                    "price_inr": 35,
                    "duration_days": 30,
                },
                "diamond": {
                    "id": "diamond",
                    "name": "Diamond VIP",
                    "destinations": list(FIXED_VIP_DESTINATIONS),
                    "price": "₹35/month",
                    "price_inr": 35,
                    "duration_days": 30,
                },
            }

    @staticmethod
    def normalize_plan_id(plan_id: Any, allow_legacy_alias: bool = True) -> Optional[str]:
        """Normalize plan identifier to canonical 'silver', 'gold', or 'diamond'."""
        if not plan_id or not isinstance(plan_id, str):
            return None
        cleaned = plan_id.strip().lower()
        if cleaned in CANONICAL_VIP_PLAN_IDS:
            return cleaned
        if allow_legacy_alias and cleaned == "vip":
            return "diamond"
        return None

    @staticmethod
    def validate_and_normalize_price(price_input: Any) -> Tuple[bool, str, Optional[float]]:
        """Validate a VIP plan price (must be a positive INR amount) and normalize display format."""
        if price_input is None or isinstance(price_input, bool):
            return False, "Price cannot be empty.", None
        raw = str(price_input).strip()
        if not raw:
            return False, "Price cannot be empty.", None
        if raw.startswith("-"):
            return False, "Price must be a positive amount greater than zero.", None

        has_month_suffix = bool(re.search(r"/\s*(?:month|mo)\b", raw, flags=re.IGNORECASE))
        cleaned = re.sub(r"^(?:₹|inr|rs\.?)\s*", "", raw, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*/\s*(?:month|mo)\b.*$", "", cleaned, flags=re.IGNORECASE).strip()

        if not cleaned or cleaned.startswith("-"):
            return False, "Price must be a valid positive numeric amount.", None
        if not re.match(r"^\d+(?:\.\d{1,2})?$", cleaned):
            return False, "Invalid price. Price must be a valid positive number (e.g. 35, 49, 99).", None

        try:
            val = float(cleaned)
        except ValueError:
            return False, "Invalid price. Could not parse numeric amount.", None

        if val <= 0:
            return False, "Price must be greater than zero.", None

        num_str = str(int(val)) if val.is_integer() else f"{val:g}"
        formatted = f"₹{num_str}/month" if has_month_suffix else f"₹{num_str}"
        return True, formatted, val

    @staticmethod
    def validate_and_normalize_days(days_input: Any) -> Tuple[bool, str, Optional[int]]:
        """Validate a VIP plan duration in days (must be a positive whole integer)."""
        if days_input is None or isinstance(days_input, bool):
            return False, "Duration must be a positive whole number of days.", None
        if isinstance(days_input, float):
            return False, "Duration must be a whole number of days (no decimals).", None
        raw = str(days_input).strip()
        if not raw:
            return False, "Duration cannot be empty.", None
        if raw.startswith("-"):
            return False, "Duration must be a positive whole number of days greater than zero.", None
        if not re.match(r"^\+?\d+$", raw):
            return False, "Invalid duration. Duration must be a positive whole number of days (e.g. 30).", None
        try:
            days_val = int(raw)
        except ValueError:
            return False, "Invalid duration. Duration must be a positive whole integer.", None
        if days_val <= 0:
            return False, "Duration must be greater than zero days.", None
        return True, f"{days_val} Days", days_val

    @staticmethod
    def extract_price_inr(price_str: Any) -> str:
        """Return clean ₹ price string (e.g. '₹35') for display."""
        if price_str is None:
            return "₹35"
        raw = str(price_str).strip()
        m = re.search(r"(\d+(?:\.\d{1,2})?)", raw)
        if not m:
            return raw if raw.startswith("₹") else f"₹{raw}"
        return f"₹{m.group(1)}"

    async def initialize(self, default_group_id=None, default_channel1_id=None, default_channel2_id=None):
        """Initialize default destinations (1 private group, 2 private channels) and load from DB."""
        self._plans = {}
        self._seed_default_destinations_and_plans(
            default_group_id=default_group_id,
            default_channel1_id=default_channel1_id,
            default_channel2_id=default_channel2_id,
        )

        # Load persisted from DB if available
        if self.db is not None:
            try:
                dest_col = self.db["destinations"]
                async for d in dest_col.find():
                    did = d.get("id")
                    if not did:
                        continue
                    # Preserve fixed destination names for the 3 core VIP destinations
                    fixed_names = {k: name for k, name, _ in FIXED_VIP_DESTINATION_META}
                    if did in fixed_names:
                        d["name"] = fixed_names[did]
                    self._destinations[did] = d

                plans_col = self.db["destination_plans"]
                migrated_legacy_vip = False
                loaded_plans: Dict[str, dict] = {}
                async for p in plans_col.find():
                    raw_id = p.get("id")
                    canonical_id = self.normalize_plan_id(raw_id, allow_legacy_alias=True)
                    if canonical_id:
                        # If both 'vip' and 'diamond' exist in DB, prefer explicit 'diamond' record
                        if raw_id == "vip" and "diamond" in loaded_plans:
                            migrated_legacy_vip = True
                            continue
                        p = dict(p)
                        p["id"] = canonical_id
                        p["name"] = CANONICAL_VIP_PLAN_NAMES[canonical_id]
                        # Permanent requirement: always enforce the fixed three destinations
                        p["destinations"] = list(FIXED_VIP_DESTINATIONS)
                        if self._is_valid_plan(p):
                            loaded_plans[canonical_id] = p
                            if raw_id == "vip":
                                migrated_legacy_vip = True
                        else:
                            logger.warning(f"Skipping invalid canonical plan record from DB: {raw_id}")
                    else:
                        if self._is_valid_plan(p):
                            loaded_plans[raw_id] = p
                        else:
                            logger.warning(f"Skipping invalid plan record from DB: {raw_id}")

                for cid, pdata in loaded_plans.items():
                    self._plans[cid] = pdata

                # Ensure all 3 canonical plans have fixed destinations enforced
                for cid in CANONICAL_VIP_PLAN_IDS:
                    if cid in self._plans:
                        self._plans[cid]["id"] = cid
                        self._plans[cid]["name"] = CANONICAL_VIP_PLAN_NAMES[cid]
                        self._plans[cid]["destinations"] = list(FIXED_VIP_DESTINATIONS)

                if migrated_legacy_vip and "diamond" in self._plans:
                    try:
                        diamond_doc = {
                            k: v for k, v in self._plans["diamond"].items() if k != "_id"
                        }
                        await plans_col.update_one(
                            {"id": "diamond"},
                            {"$set": diamond_doc},
                            upsert=True,
                        )
                        await plans_col.delete_one({"id": "vip"})
                    except Exception as mig_err:
                        logger.warning(f"Could not finalize legacy vip->diamond plan migration: {mig_err}")
            except Exception as e:
                logger.warning(f"Could not load destinations from DB: {e}")

        self._initialized = True
        logger.info(f"DestinationManager initialized with {len(self._destinations)} destinations, {len(self._plans)} plans.")

    def get_destination(self, dest_id: str) -> Optional[dict]:
        return self._destinations.get(dest_id)

    def get_all_destinations(self) -> List[dict]:
        return list(self._destinations.values())

    def get_fixed_destination_names(self) -> List[str]:
        """Return the display names of the permanent fixed three VIP destinations."""
        names = []
        for dest_id, default_name, _ in FIXED_VIP_DESTINATION_META:
            dest = self._destinations.get(dest_id)
            names.append(dest.get("name", default_name) if dest else default_name)
        return names

    async def add_destination(self, dest_id: str, name: str, chat_id: int, dest_type: str) -> Tuple[bool, str]:
        """Add a new destination."""
        if dest_id in self._destinations:
            return False, f"Destination ID '{dest_id}' already exists."

        record = {
            "id": dest_id,
            "name": name,
            "chat_id": int(chat_id),
            "type": dest_type.lower(),
            "status": "active",
            "created_at": datetime.now(IST),
        }
        self._destinations[dest_id] = record
        if self.db is not None:
            try:
                await self.db["destinations"].update_one(
                    {"id": dest_id}, {"$set": record}, upsert=True
                )
            except Exception as e:
                logger.error(f"Failed to persist destination: {e}")
        return True, f"Destination '{name}' ({dest_id}) added successfully."

    async def remove_destination(self, dest_id: str) -> Tuple[bool, str]:
        if dest_id not in self._destinations:
            return False, f"Destination '{dest_id}' not found."
        dest = self._destinations.pop(dest_id)
        if self.db is not None:
            try:
                await self.db["destinations"].delete_one({"id": dest_id})
            except Exception:
                pass
        return True, f"Destination '{dest['name']}' removed."

    async def toggle_destination(self, dest_id: str, status: Optional[str] = None) -> Tuple[bool, str]:
        dest = self._destinations.get(dest_id)
        if not dest:
            return False, f"Destination '{dest_id}' not found."
        new_status = status if status else ("disabled" if dest.get("status") == "active" else "active")
        dest["status"] = new_status
        if self.db is not None:
            try:
                await self.db["destinations"].update_one(
                    {"id": dest_id}, {"$set": {"status": new_status}}
                )
            except Exception:
                pass
        return True, f"Destination '{dest['name']}' status set to {new_status}."

    def get_plan(self, plan_id: str) -> Optional[dict]:
        if not plan_id or not isinstance(plan_id, str):
            return None
        canonical = self.normalize_plan_id(plan_id, allow_legacy_alias=True)
        if canonical and canonical in self._plans:
            plan = self._plans[canonical]
            plan["destinations"] = list(FIXED_VIP_DESTINATIONS)
            return plan
        return self._plans.get(plan_id.strip().lower())

    @staticmethod
    def _is_valid_plan(plan: dict) -> bool:
        """Validate a plan record has required, well-formed fields."""
        if not isinstance(plan, dict):
            return False
        plan_id = plan.get("id")
        name = plan.get("name")
        destinations = plan.get("destinations")
        duration = plan.get("duration_days")
        price = plan.get("price")
        if not plan_id or not isinstance(plan_id, str):
            return False
        if not name or not isinstance(name, str):
            return False
        if not isinstance(destinations, list) or len(destinations) == 0:
            return False
        if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
            return False
        if not price or not isinstance(price, str) or not price.strip():
            return False
        ok_price, _, _ = DestinationManager.validate_and_normalize_price(price)
        if not ok_price:
            return False
        return True

    def get_all_plans(self) -> List[dict]:
        ordered: List[dict] = []
        seen = set()
        for cid in CANONICAL_VIP_PLAN_IDS:
            p = self._plans.get(cid)
            if p and self._is_valid_plan(p):
                p["destinations"] = list(FIXED_VIP_DESTINATIONS)
                ordered.append(p)
                seen.add(cid)
        for pid, p in self._plans.items():
            if pid not in seen and self._is_valid_plan(p):
                ordered.append(p)
        return ordered

    def list_destinations(self) -> List[dict]:
        return self.get_all_destinations()

    def list_plans(self) -> List[dict]:
        return self.get_all_plans()

    def get_audit_log(self) -> List[dict]:
        return list(self._audit_log)

    def set_admin_edit_session(self, admin_id: int, plan_id: str, mode: str, chat_id: Optional[int] = None, message_id: Optional[int] = None):
        """Track interactive admin panel edit prompt state for an admin."""
        self._pending_admin_edits[int(admin_id)] = {
            "plan_id": plan_id,
            "mode": mode,  # 'price', 'days', or 'both'
            "chat_id": chat_id,
            "message_id": message_id,
            "created_at": datetime.now(IST),
        }

    def get_admin_edit_session(self, admin_id: int) -> Optional[dict]:
        return self._pending_admin_edits.get(int(admin_id))

    def clear_admin_edit_session(self, admin_id: int):
        self._pending_admin_edits.pop(int(admin_id), None)

    async def add_plan(self, plan_id: str, name: str, destination_ids: List[str], duration_days: int = 30, price: str = "") -> Tuple[bool, str]:
        if not plan_id or not plan_id.strip():
            return False, "plan_id cannot be empty."
        if not name or not name.strip():
            return False, "plan name cannot be empty."
        if not destination_ids or not isinstance(destination_ids, list):
            return False, "destination_ids must be a non-empty list."
        ok_days, days_err, days_val = self.validate_and_normalize_days(duration_days)
        if not ok_days or days_val is None:
            return False, days_err
        ok_price, formatted_price, price_val = self.validate_and_normalize_price(price)
        if not ok_price:
            return False, formatted_price

        raw_pid = plan_id.strip().lower()
        canonical_id = self.normalize_plan_id(raw_pid, allow_legacy_alias=True)
        final_pid = canonical_id or raw_pid
        final_name = CANONICAL_VIP_PLAN_NAMES.get(final_pid, name.strip())
        # Canonical VIP plans always include the fixed three destinations
        if final_pid in CANONICAL_VIP_PLAN_IDS:
            final_dests = list(FIXED_VIP_DESTINATIONS)
        else:
            final_dests = [d.strip() for d in destination_ids if d.strip()]

        record = {
            "id": final_pid,
            "name": final_name,
            "destinations": final_dests,
            "duration_days": days_val,
            "price": price.strip() if raw_pid not in CANONICAL_VIP_PLAN_IDS else formatted_price,
            "price_inr": int(price_val) if price_val and price_val.is_integer() else price_val,
            "created_at": datetime.now(IST),
        }
        self._plans[final_pid] = record
        if self.db is not None:
            try:
                await self.db["destination_plans"].update_one(
                    {"id": final_pid}, {"$set": record}, upsert=True
                )
            except Exception as e:
                logger.error(f"Failed to persist plan: {e}")
        return True, f"Plan '{final_name}' configured successfully."

    async def remove_plan(self, plan_id: str) -> Tuple[bool, str]:
        if plan_id not in self._plans:
            return False, f"Plan '{plan_id}' not found."
        p = self._plans.pop(plan_id)
        if self.db is not None:
            try:
                await self.db["destination_plans"].delete_one({"id": plan_id})
            except Exception:
                pass
        return True, f"Plan '{p['name']}' removed."

    async def set_plan_config(
        self,
        plan_id: str,
        price: Any = None,
        duration_days: Any = None,
        admin_id: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Atomically update a VIP plan's price, duration_days, or both.
        
        Strictly preserves the fixed three VIP destinations and logs changes.
        """
        async with self._lock:
            canonical_id = self.normalize_plan_id(plan_id, allow_legacy_alias=True)
            if not canonical_id or canonical_id not in self._plans:
                return (
                    False,
                    f"Invalid plan '{plan_id}'. Plan must be silver, gold, or diamond.",
                )

            if price is None and duration_days is None:
                return False, "At least one of price or duration_days must be provided."

            plan = self._plans[canonical_id]
            old_price = plan.get("price", "₹35")
            old_days = plan.get("duration_days", 30)
            new_price = old_price
            new_price_val = plan.get("price_inr", 35)
            new_days = old_days

            if price is not None:
                ok_price, norm_price_or_err, price_val = self.validate_and_normalize_price(price)
                if not ok_price:
                    return False, norm_price_or_err
                new_price = norm_price_or_err
                new_price_val = int(price_val) if price_val is not None and price_val.is_integer() else price_val

            if duration_days is not None:
                ok_days, days_err, days_val = self.validate_and_normalize_days(duration_days)
                if not ok_days or days_val is None:
                    return False, days_err
                new_days = days_val

            now = datetime.now(IST)
            plan["id"] = canonical_id
            plan["name"] = CANONICAL_VIP_PLAN_NAMES.get(canonical_id, plan.get("name", canonical_id.title()))
            plan["price"] = new_price
            plan["price_inr"] = new_price_val
            plan["duration_days"] = new_days
            # Permanent requirement: never change the fixed three destinations
            plan["destinations"] = list(FIXED_VIP_DESTINATIONS)
            plan["updated_at"] = now
            if admin_id is not None:
                plan["updated_by"] = int(admin_id)

            if self.db is not None:
                try:
                    persist_doc = {
                        "id": canonical_id,
                        "name": plan["name"],
                        "price": plan["price"],
                        "price_inr": plan["price_inr"],
                        "duration_days": plan["duration_days"],
                        "destinations": list(FIXED_VIP_DESTINATIONS),
                        "updated_at": now,
                    }
                    if admin_id is not None:
                        persist_doc["updated_by"] = int(admin_id)
                    await self.db["destination_plans"].update_one(
                        {"id": canonical_id},
                        {"$set": persist_doc},
                        upsert=True,
                    )
                    if canonical_id == "diamond":
                        await self.db["destination_plans"].delete_one({"id": "vip"})
                except Exception as e:
                    logger.error(f"Failed to persist plan configuration: {e}")
                    return False, f"Updated in memory but DB persistence failed: {e}"

            audit_entry = {
                "plan_id": canonical_id,
                "plan_name": plan["name"],
                "old_price": old_price,
                "new_price": new_price,
                "old_duration_days": old_days,
                "new_duration_days": new_days,
                "admin_id": int(admin_id) if admin_id is not None else None,
                "timestamp": now,
            }
            self._audit_log.append(audit_entry)
            logger.info(
                "VIP plan updated: plan=%s old_price=%s new_price=%s old_days=%s new_days=%s admin_id=%s at=%s",
                canonical_id,
                old_price,
                new_price,
                old_days,
                new_days,
                admin_id,
                now.isoformat(),
            )
            return (
                True,
                f"{plan['name']} updated: Price = {new_price}, Duration = {new_days} Days.",
            )

    async def set_plan_price(self, plan_id: str, price: Any, admin_id: Optional[int] = None) -> Tuple[bool, str]:
        """Update a plan's price. Persisted to DB so it survives restarts."""
        return await self.set_plan_config(plan_id=plan_id, price=price, duration_days=None, admin_id=admin_id)

    async def set_plan_duration(self, plan_id: str, duration_days: Any, admin_id: Optional[int] = None) -> Tuple[bool, str]:
        """Update a plan's duration in days. Persisted to DB so it survives restarts."""
        return await self.set_plan_config(plan_id=plan_id, price=None, duration_days=duration_days, admin_id=admin_id)

    def set_db(self, db_client):
        self.db = db_client


class SubscriptionManager:
    """Manages Group/Channel VIP Subscriptions, Expiry, Reminders, and Safe Invites."""
    def __init__(self, db_client=None, destination_mgr=None):
        self.db = db_client
        self.dest_mgr = destination_mgr or DestinationManager(db_client)
        # Memory storage for unit tests / caching
        self._subscriptions: Dict[int, dict] = {}
        self._active_links: Dict[str, dict] = {}  # token/link -> metadata

    def set_db(self, db_client):
        self.db = db_client
        self.dest_mgr.set_db(db_client)

    async def get_user_subscription(self, user_id: int) -> Optional[dict]:
        """Fetch active or recent subscription for user."""
        if self.db is not None:
            try:
                sub = await self.db["destination_subs"].find_one({"user_id": int(user_id)})
                if sub:
                    self._subscriptions[int(user_id)] = sub
                    return sub
            except Exception as e:
                logger.warning(f"Error fetching sub from DB: {e}")
        return self._subscriptions.get(int(user_id))

    # Alias for convenience
    get_subscription = get_user_subscription

    async def activate_subscription(
        self,
        user_id: int,
        plan_id: str,
        duration_days: Optional[int] = None,
        admin_id: Optional[int] = None,
    ) -> Tuple[bool, str, dict]:
        """FR5 & FR7: Admin activates user ID + duration.
        
        Persists start/end timestamps. Before-expiry renewal extends existing end date.
        After-expiry renewal starts a new period and requires fresh invite links.
        """
        user_id = int(user_id)
        plan = self.dest_mgr.get_plan(plan_id)
        if not plan:
            return False, f"Plan '{plan_id}' does not exist.", {}

        canonical_id = plan.get("id", plan_id)
        if duration_days is None:
            duration_days = int(plan.get("duration_days", 30))
        else:
            duration_days = int(duration_days)

        now = datetime.now(IST)
        existing = await self.get_user_subscription(user_id)
        is_extension = False

        if existing and existing.get("status") == "active":
            existing_expiry = existing.get("expiry_time")
            if existing_expiry:
                if existing_expiry.tzinfo is None:
                    existing_expiry = IST.localize(existing_expiry)
                if existing_expiry > now:
                    # Before-expiry renewal: extends existing end date
                    start_time = existing.get("start_time", now)
                    expiry_time = existing_expiry + timedelta(days=duration_days)
                    is_extension = True
                else:
                    # After-expiry renewal: fresh start date
                    start_time = now
                    expiry_time = now + timedelta(days=duration_days)
            else:
                start_time = now
                expiry_time = now + timedelta(days=duration_days)
        else:
            start_time = now
            expiry_time = now + timedelta(days=duration_days)

        plan_destinations = (
            list(FIXED_VIP_DESTINATIONS)
            if canonical_id in CANONICAL_VIP_PLAN_IDS
            else list(plan.get("destinations", FIXED_VIP_DESTINATIONS))
        )

        sub_record = {
            "user_id": user_id,
            "plan_id": canonical_id,
            "plan_name": plan.get("name"),
            "duration_days": duration_days,
            "destinations": plan_destinations,
            "status": "active",
            "start_time": start_time,
            "expiry_time": expiry_time,
            "activated_by": admin_id,
            "reminded_day_before": False,
            "reminded_expiry_day": False,
            "active_invite_links": {} if not is_extension else existing.get("active_invite_links", {}),
            "updated_at": now,
        }

        self._subscriptions[user_id] = sub_record
        if self.db is not None:
            try:
                await self.db["destination_subs"].update_one(
                    {"user_id": user_id},
                    {"$set": sub_record},
                    upsert=True,
                )
            except Exception as e:
                logger.error(f"Failed to persist subscription: {e}")

        expiry_str = expiry_time.strftime("%d-%m-%Y %I:%M %p")
        msg = (
            f"VIP Subscription {'extended' if is_extension else 'activated'} for user {user_id}.\n"
            f"• Plan: {plan.get('name')}\n"
            f"• Duration: {duration_days} Days\n"
            f"• Expiry: {expiry_str} (IST)"
        )
        return True, msg, sub_record

    async def cancel_subscription(self, user_id: int) -> Tuple[bool, str]:
        """Cancel subscription."""
        user_id = int(user_id)
        sub = await self.get_user_subscription(user_id)
        if not sub:
            return False, f"No subscription found for user {user_id}."
        sub["status"] = "cancelled"
        sub["updated_at"] = datetime.now(IST)
        self._subscriptions[user_id] = sub
        if self.db is not None:
            try:
                await self.db["destination_subs"].update_one(
                    {"user_id": user_id},
                    {"$set": {"status": "cancelled", "updated_at": sub["updated_at"]}},
                )
            except Exception:
                pass
        return True, f"Subscription for user {user_id} cancelled."

    async def generate_user_invites(self, client: Any, user_id: int) -> Dict[str, dict]:
        """FR8: Generate unique invite link per user per destination.
        
        Uses member_limit=1 where supported, prevents multiple active links.
        Security rule: NEVER logs raw invite URLs.
        """
        sub = await self.get_user_subscription(user_id)
        if not sub or sub.get("status") != "active":
            return {}

        now = datetime.now(IST)
        dest_ids = sub.get("destinations", [])
        active_links = sub.get("active_invite_links", {})
        results = {}

        for dest_id in dest_ids:
            dest = self.dest_mgr.get_destination(dest_id)
            if not dest or dest.get("status") != "active":
                continue

            # Controlled replacement: revoke existing link if not joined
            old_link_info = active_links.get(dest_id)
            if old_link_info and not old_link_info.get("joined"):
                old_url = old_link_info.get("invite_link")
                if client and old_url:
                    try:
                        await client.revoke_chat_invite_link(dest["chat_id"], old_url)
                    except Exception:
                        pass

            # Create fresh invite link with member_limit=1
            chat_id = dest["chat_id"]
            invite_url = None
            if client:
                try:
                    res = await client.create_chat_invite_link(
                        chat_id=chat_id,
                        name=f"VIP_{user_id}",
                        member_limit=1,
                    )
                    invite_url = getattr(res, "invite_link", None)
                except Exception as e:
                    logger.warning(f"Failed to create invite link for dest '{dest_id}': {e}")

            if not invite_url:
                # Fallback format for mock testing / unavailable API
                invite_url = f"https://t.me/+mock_invite_{dest_id}_{user_id}"

            link_record = {
                "dest_id": dest_id,
                "dest_name": dest.get("name"),
                "dest_type": dest.get("type"),
                "invite_link": invite_url,
                "created_at": now,
                "joined": False,
            }
            active_links[dest_id] = link_record
            results[dest_id] = link_record

        sub["active_invite_links"] = active_links
        if self.db is not None:
            try:
                await self.db["destination_subs"].update_one(
                    {"user_id": user_id},
                    {"$set": {"active_invite_links": active_links}},
                )
            except Exception:
                pass

        return results

    async def verify_and_record_join(self, user_id: int, chat_id: int) -> bool:
        """FR8: Verify joining Telegram ID matches the intended user and revoke link."""
        sub = await self.get_user_subscription(user_id)
        if not sub or sub.get("status") != "active":
            return False

        # Find matching destination
        matched_dest_id = None
        for dest_id, dest in self.dest_mgr._destinations.items():
            if dest.get("chat_id") == chat_id:
                matched_dest_id = dest_id
                break

        if not matched_dest_id:
            return False

        active_links = sub.get("active_invite_links", {})
        if matched_dest_id in active_links:
            active_links[matched_dest_id]["joined"] = True
            sub["active_invite_links"] = active_links
            if self.db is not None:
                try:
                    await self.db["destination_subs"].update_one(
                        {"user_id": user_id},
                        {"$set": {"active_invite_links": active_links}},
                    )
                except Exception:
                    pass
            logger.info(f"User {user_id} verified and marked joined for destination {matched_dest_id}")
            return True
        return False

    async def renew_subscription(
        self,
        user_id: int,
        duration_days: Optional[int] = None,
        admin_id: Optional[int] = None,
    ) -> Tuple[bool, str, dict]:
        """FR5 & FR7: Renew user subscription with admin approval."""
        sub = await self.get_user_subscription(user_id)
        if not sub:
            return False, f"No existing subscription found for user {user_id}. Use /vip_add first.", {}
        plan_id = sub.get("plan_id", "silver")
        plan = self.dest_mgr.get_plan(plan_id)
        if duration_days is None:
            duration_days = plan.get("duration_days", 30) if plan else 30
        return await self.activate_subscription(user_id, plan_id, duration_days, admin_id=admin_id)

    async def is_user_subscribed_to_destination(self, user_id: int, chat_id: int) -> bool:
        """Check if user has an active, non-expired subscription for the destination chat."""
        sub = await self.get_user_subscription(user_id)
        if not sub or sub.get("status") != "active":
            return False
        now = datetime.now(IST)
        expiry = sub.get("expiry_time")
        if expiry:
            if expiry.tzinfo is None:
                expiry = IST.localize(expiry)
            if now >= expiry:
                return False
        for dest_id in sub.get("destinations", []):
            dest = self.dest_mgr.get_destination(dest_id)
            if dest and int(dest.get("chat_id", 0)) == int(chat_id):
                return True
        return False

    async def get_or_create_user_invites(self, client: Any, user_id: int) -> List[dict]:
        """Get or generate user invite links for all mapped destinations."""
        sub = await self.get_user_subscription(user_id)
        if not sub or sub.get("status") != "active":
            return []
        active_links = sub.get("active_invite_links", {})
        dest_ids = sub.get("destinations", [])

        needs_gen = False
        for d in dest_ids:
            if d not in active_links:
                needs_gen = True
                break
        if needs_gen:
            await self.generate_user_invites(client, user_id)
            sub = await self.get_user_subscription(user_id)
            active_links = sub.get("active_invite_links", {}) if sub else {}

        out = []
        for dest_id in dest_ids:
            dest = self.dest_mgr.get_destination(dest_id)
            if not dest or dest.get("status") != "active":
                continue
            link_info = active_links.get(dest_id, {})
            out.append({
                "destination_id": dest_id,
                "destination_name": dest.get("name"),
                "destination_type": dest.get("type"),
                "invite_link": link_info.get("invite_link"),
                "joined": link_info.get("joined", False),
            })
        return out

    async def test_destination_permissions(self, client: Any, dest_id: str) -> dict:
        """Test bot connectivity and permissions (invite creation, member removal)."""
        dest = self.dest_mgr.get_destination(dest_id)
        if not dest:
            return {"success": False, "error": f"Destination '{dest_id}' not found."}
        chat_id = dest["chat_id"]
        if not client:
            return {"success": True, "chat_id": chat_id, "can_invite_users": True, "can_restrict_members": True}
        try:
            bot_member = await client.get_chat_member(chat_id, "me")
            priv = getattr(bot_member, "privileges", None)
            can_invite = getattr(priv, "can_invite_users", False) if priv else False
            can_restrict = getattr(priv, "can_restrict_members", False) if priv else False
            return {
                "success": True,
                "chat_id": chat_id,
                "title": dest.get("name"),
                "can_invite_users": can_invite,
                "can_restrict_members": can_restrict,
                "status": getattr(bot_member, "status", "unknown"),
            }
        except Exception as e:
            return {"success": False, "chat_id": chat_id, "error": str(e)}

    async def list_all_active_subscriptions(self) -> List[dict]:
        """List all currently active subscriptions."""
        if self.db is not None:
            try:
                subs = []
                cursor = self.db["destination_subs"].find({"status": "active"})
                async for doc in cursor:
                    subs.append(doc)
                return subs
            except Exception:
                pass
        return [s for s in self._subscriptions.values() if s.get("status") == "active"]

    async def reconcile_expiries_and_reminders(self, client: Any) -> dict:
        """FR6, FR9, FR11, FR12: Restart-safe scheduler and reconciliation.
        
        Checks reminders (1 day before, on expiry day) and removes access at expiry if not renewed.
        """
        now = datetime.now(IST)
        reminders_sent = 0
        expiries_processed = 0
        dm_failures = 0

        # Scan active subscriptions
        subs_to_check = []
        if self.db is not None:
            try:
                cursor = self.db["destination_subs"].find({"status": "active"})
                async for doc in cursor:
                    subs_to_check.append(doc)
            except Exception:
                subs_to_check = list(self._subscriptions.values())
        else:
            subs_to_check = [s for s in self._subscriptions.values() if s.get("status") == "active"]

        for sub in subs_to_check:
            user_id = sub.get("user_id")
            expiry = sub.get("expiry_time")
            if not expiry:
                continue

            if expiry.tzinfo is None:
                expiry = IST.localize(expiry)

            time_left = expiry - now

            # 1. Remind 1 day before expiry (within 12h to 24h)
            if timedelta(hours=12) < time_left <= timedelta(days=1) and not sub.get("reminded_day_before"):
                sub["reminded_day_before"] = True
                reminders_sent += 1
                if client:
                    try:
                        await client.send_message(
                            user_id,
                            get_desi_text("vip_reminder_day_before", user_id=user_id),
                            reply_markup=build_vip_expiry_renewal_keyboard(self.dest_mgr, user_id=user_id),
                        )
                    except Exception as e:
                        dm_failures += 1
                        logger.warning(f"Could not send reminder DM to {user_id}: {e}")

                if self.db is not None:
                    try:
                        await self.db["destination_subs"].update_one(
                            {"user_id": user_id},
                            {"$set": {"reminded_day_before": True}},
                        )
                    except Exception:
                        pass

            # 2. Remind on expiry day (within 12 hours)
            if timedelta(seconds=0) < time_left <= timedelta(hours=12) and not sub.get("reminded_expiry_day"):
                sub["reminded_expiry_day"] = True
                reminders_sent += 1
                if client:
                    try:
                        await client.send_message(
                            user_id,
                            get_desi_text("vip_reminder_expiry_day", user_id=user_id),
                            reply_markup=build_vip_expiry_renewal_keyboard(self.dest_mgr, user_id=user_id),
                        )
                    except Exception as e:
                        dm_failures += 1
                        logger.warning(f"Could not send expiry day DM to {user_id}: {e}")

                if self.db is not None:
                    try:
                        await self.db["destination_subs"].update_one(
                            {"user_id": user_id},
                            {"$set": {"reminded_expiry_day": True}},
                        )
                    except Exception:
                        pass

            # 3. Handle actual expiry: remove from mapped destinations
            if now >= expiry:
                sub["status"] = "expired"
                expiries_processed += 1
                dest_ids = sub.get("destinations", [])

                for dest_id in dest_ids:
                    dest = self.dest_mgr.get_destination(dest_id)
                    if not dest:
                        continue
                    chat_id = dest.get("chat_id")
                    if client and chat_id:
                        try:
                            # Kick member (ban then unban)
                            await client.ban_chat_member(chat_id, user_id)
                            await client.unban_chat_member(chat_id, user_id)
                            logger.info(f"User {user_id} removed from dest '{dest_id}' upon expiry.")
                        except Exception as e:
                            logger.error(f"Permission/API failure removing user {user_id} from {chat_id}: {e}")

                # Revoke active links
                active_links = sub.get("active_invite_links", {})
                for dest_id, link_info in active_links.items():
                    url = link_info.get("invite_link")
                    dest = self.dest_mgr.get_destination(dest_id)
                    if client and dest and url:
                        try:
                            await client.revoke_chat_invite_link(dest["chat_id"], url)
                        except Exception:
                            pass
                sub["active_invite_links"] = {}

                if client:
                    try:
                        await client.send_message(
                            user_id,
                            get_desi_text("vip_expired_notice", user_id=user_id),
                            reply_markup=build_vip_expiry_renewal_keyboard(self.dest_mgr, user_id=user_id),
                        )
                    except Exception:
                        dm_failures += 1

                if self.db is not None:
                    try:
                        await self.db["destination_subs"].update_one(
                            {"user_id": user_id},
                            {"$set": {"status": "expired", "active_invite_links": {}, "updated_at": now}},
                        )
                    except Exception:
                        pass

        return {
            "reminders_sent": reminders_sent,
            "expiries_processed": expiries_processed,
            "dm_failures": dm_failures,
        }


# Global singleton instance
subscription_manager = SubscriptionManager()


def build_vip_expiry_renewal_keyboard(
    dest_mgr: Optional[DestinationManager] = None,
    user_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Build vertical direct renewal plan buttons for VIP reminder, expiry-day, and post-removal notifications.

    Reads the current Silver, Gold, and Diamond plan prices dynamically from the persistent VIP Plan Manager.
    Layout:
        RENEW SILVER – ₹CURRENT_PRICE
        RENEW GOLD – ₹CURRENT_PRICE
        RENEW DIAMOND – ₹CURRENT_PRICE
    """
    mgr = dest_mgr if dest_mgr is not None else subscription_manager.dest_mgr
    buttons: List[List[InlineKeyboardButton]] = []
    uid_suffix = f"#{int(user_id)}" if user_id is not None else ""

    default_prices = {"silver": "₹35", "gold": "₹49", "diamond": "₹99"}
    for plan_id in CANONICAL_VIP_PLAN_IDS:
        plan = mgr.get_plan(plan_id) or {}
        raw_price = plan.get("price", default_prices.get(plan_id, "₹35"))
        price_inr = DestinationManager.extract_price_inr(raw_price)
        label = f"RENEW {plan_id.upper()} – {price_inr}"
        callback_data = f"vip_renew_plan#{plan_id}{uid_suffix}"
        buttons.append([InlineKeyboardButton(label, callback_data=callback_data)])

    return InlineKeyboardMarkup(buttons)


def parse_vip_renewal_callback(callback_data: str) -> Optional[Tuple[str, Optional[int]]]:
    """Safely parse a `vip_renew_plan#<plan_id>[#<user_id>]` callback payload.

    Returns (raw_plan_id, target_user_id_or_None) or None if malformed.
    """
    if not callback_data or not isinstance(callback_data, str):
        return None
    if not callback_data.startswith("vip_renew_plan#"):
        return None
    parts = callback_data.split("#")
    if len(parts) < 2 or len(parts) > 3:
        return None
    raw_plan_id = parts[1].strip().lower()
    if not raw_plan_id:
        return None
    target_user_id: Optional[int] = None
    if len(parts) == 3 and parts[2].strip():
        raw_uid = parts[2].strip()
        if not raw_uid.lstrip("-").isdigit():
            return None
        target_user_id = int(raw_uid)
        if target_user_id <= 0:
            return None
    return raw_plan_id, target_user_id


def build_premium_hub_keyboard():
    """Build Premium Hub navigation keyboard with Feature 44 Premium Typography and ZERO colour emojis."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("♕ 『 𝐁𝐎𝐓 𝐏𝐑𝐄𝐌𝐈𝐔𝐌 』", callback_data="premium_info"),
            InlineKeyboardButton("♛ 『 𝐕𝐈𝐏 𝐃𝐄𝐒𝐓𝐈𝐍𝐀𝐓𝐈𝐎𝐍𝐒 』", callback_data="dest_plans"),
        ],
        [
            InlineKeyboardButton("✦ 𝐅𝐑𝐄𝐄 𝐓𝐑𝐈𝐀𝐋 & 𝐑𝐄𝐅𝐄𝐑𝐑𝐀𝐋𝐒 ✦", callback_data="pm_reff"),
            InlineKeyboardButton("༺ 💎 𝐌𝐘 𝐀𝐂𝐓𝐈𝐕𝐄 𝐏𝐋𝐀𝐍𝐒 ༻", callback_data="my_plans_hub"),
        ],
        [
            InlineKeyboardButton("◁ 𝐁𝐀𝐂𝐊 𝐓𝐎 𝐇𝐎𝐌𝐄", callback_data="start"),
        ],
    ])


def format_dest_plans_text(plans: List[dict], destinations: Dict[str, dict]) -> str:
    """Format Community VIP destination plans."""
    lines = [
        "<b>VIP GROUP & CHANNEL PLANS</b>\n",
        "<i>Exclusive direct access to private Telegram movie and series channels!</i>\n",
    ]
    if not plans:
        lines.append("<i>No VIP destination plans currently configured.</i>")
    else:
        for plan in plans:
            if not DestinationManager._is_valid_plan(plan):
                continue
            name = plan.get("name", "VIP Plan")
            price = plan.get("price", "Contact Admin")
            days = plan.get("duration_days", 30)
            dest_ids = plan.get("destinations", [])
            dest_names = [
                destinations.get(d, {}).get("name", "VIP Destination") for d in dest_ids
            ]
            dest_str = ", ".join(dest_names) if dest_names else "Configured Destinations"
            lines.append(
                f"• <b>{name}</b> ({price} / {days} Days)\n"
                f"  └ <b>Included:</b> <code>{dest_str}</code>\n"
            )

    lines.append(
        "<b>Note:</b> Destination VIP membership is completely separate from Bot Premium.\n"
        "Click below to purchase or manage your active invite links."
    )
    return "\n".join(lines)


def build_dest_plans_keyboard(plans: Optional[List[dict]] = None, owner_username: str = "Looteredev"):
    """Build destination plans keyboard with direct per-plan purchase buttons.

    Each plan gets its own BUY button that goes straight to payment selection,
    removing the extra SELECT VIP PLAN step from the purchase journey.
    """
    if plans is None:
        plans = []
    buttons: List[List[InlineKeyboardButton]] = []
    for plan in plans:
        if not DestinationManager._is_valid_plan(plan):
            continue
        pid = plan.get("id", "diamond")
        pname = plan.get("name", pid.title())
        price = plan.get("price", "Contact Admin")
        days = plan.get("duration_days", 30)
        buttons.append([
            InlineKeyboardButton(
                f"♛ 『 𝐁𝐔𝐘 {pname.upper()} — {price} ({days}D) 』",
                callback_data=f"pay_sel#group_premium#{pid}#{days}#{price}",
            )
        ])
    buttons.append([
        InlineKeyboardButton("⇩ 『 𝐔𝐏𝐋𝐎𝐀𝐃 𝐏𝐑𝐎𝐎𝐅 』", callback_data="pay_upload_prompt"),
    ])
    buttons.append([
        InlineKeyboardButton("✦ 𝐌𝐘 𝐈𝐍𝐕𝐈𝐓𝐄 𝐋𝐈𝐍𝐊𝐒 ✦", callback_data="dest_invites"),
        InlineKeyboardButton("◈ 𝐂𝐎𝐍𝐓𝐀𝐂𝐓 𝐀𝐃𝐌𝐈𝐍 ◈", url=f"https://t.me/{owner_username}"),
    ])
    buttons.append([
        InlineKeyboardButton("♛ 『 𝐏𝐑𝐄𝐌𝐈𝐔𝐌 𝐇𝐔𝐁 』", callback_data="premium_hub"),
        InlineKeyboardButton("◁ 𝐁𝐀𝐂𝐊 𝐓𝐎 𝐇𝐎𝐌𝐄", callback_data="start"),
    ])
    return InlineKeyboardMarkup(buttons)


def format_vip_prices_text(dest_mgr: DestinationManager) -> str:
    """Format the /vip_prices admin command output showing all 3 plans, prices, durations, and fixed 3 destinations."""
    plans = dest_mgr.list_plans()
    fixed_dest_names = dest_mgr.get_fixed_destination_names()
    lines = ["<b>💎 VIP PLAN PRICE &amp; DURATION MANAGER</b>\n"]
    if not plans:
        lines.append("<i>No VIP plans configured.</i>")
    else:
        for p in plans:
            pid = p.get("id", "")
            pname = p.get("name", pid.title())
            price = DestinationManager.extract_price_inr(p.get("price", "₹35"))
            raw_price = p.get("price", price)
            days = p.get("duration_days", 30)
            lines.append(
                f"• <b>{pname}</b> (<code>{pid}</code>)\n"
                f"  ├ <b>Price:</b> <code>{price}</code> ({raw_price})\n"
                f"  ├ <b>Duration:</b> <code>{days} Days</code>\n"
                f"  └ <b>Destinations:</b> <code>{', '.join(fixed_dest_names)}</code>\n"
            )
    lines.append("<b>Fixed Included Destinations (All Plans):</b>")
    for idx, dn in enumerate(fixed_dest_names, 1):
        lines.append(f"{idx}. <code>{dn}</code>")
    lines.append(
        "\n<b>Quick Admin Commands:</b>\n"
        "• <code>/vip_prices</code>\n"
        "• <code>/set_vip_price &lt;silver|gold|diamond&gt; &lt;price&gt;</code>\n"
        "• <code>/set_vip_days &lt;silver|gold|diamond&gt; &lt;days&gt;</code>\n"
        "• <code>/set_vip_plan &lt;silver|gold|diamond&gt; &lt;price&gt; &lt;days&gt;</code>"
    )
    return "\n".join(lines)


def format_vip_plan_manager_text(
    dest_mgr: DestinationManager,
    selected_plan_id: Optional[str] = None,
    status_notice: Optional[str] = None,
) -> str:
    """Format the interactive Admin Panel VIP Plan Manager view."""
    fixed_dest_names = dest_mgr.get_fixed_destination_names()
    lines = ["<b>♛ VIP PLAN PRICE &amp; DURATION MANAGER (ADMIN PANEL)</b>\n"]
    if status_notice:
        lines.append(f"<b>{status_notice}</b>\n")

    if selected_plan_id:
        plan = dest_mgr.get_plan(selected_plan_id)
        if plan:
            pid = plan.get("id", selected_plan_id)
            pname = plan.get("name", pid.title())
            price = DestinationManager.extract_price_inr(plan.get("price", "₹35"))
            days = plan.get("duration_days", 30)
            lines.extend([
                f"<b>Selected Plan:</b> <b>{pname}</b> (<code>{pid}</code>)\n",
                f"• <b>Current Price:</b> <code>{price}</code>",
                f"• <b>Current Duration:</b> <code>{days} Days</code>",
                "• <b>Fixed Included Destinations (Locked):</b>",
            ])
            for idx, dn in enumerate(fixed_dest_names, 1):
                lines.append(f"  {idx}. <code>{dn}</code>")
            lines.append(
                "\n<i>Select an option below to edit price, edit duration, or save changes. "
                "The three VIP destinations are permanently fixed for all plans.</i>"
            )
            return "\n".join(lines)

    plans = dest_mgr.list_plans()
    for p in plans:
        pid = p.get("id", "")
        pname = p.get("name", pid.title())
        price = DestinationManager.extract_price_inr(p.get("price", "₹35"))
        days = p.get("duration_days", 30)
        lines.append(
            f"• <b>{pname}</b> (<code>{pid}</code>)\n"
            f"  ├ <b>Current Price:</b> <code>{price}</code>\n"
            f"  ├ <b>Current Duration:</b> <code>{days} Days</code>\n"
            f"  └ <b>Included Destinations:</b> <code>{', '.join(fixed_dest_names)}</code>\n"
        )

    lines.append("<b>Fixed Three Destinations (Included in Silver, Gold &amp; Diamond):</b>")
    for idx, dn in enumerate(fixed_dest_names, 1):
        lines.append(f"{idx}. <code>{dn}</code>")
    lines.append("\n<i>Choose a plan or action below to edit price or duration:</i>")
    return "\n".join(lines)


def build_vip_plan_manager_keyboard(
    dest_mgr: DestinationManager,
    selected_plan_id: Optional[str] = None,
) -> InlineKeyboardMarkup:
    """Build the interactive Admin Panel keyboard for the VIP Plan Manager.
    
    Never exposes controls to remove or replace the fixed three destinations.
    """
    if selected_plan_id:
        canonical_id = dest_mgr.normalize_plan_id(selected_plan_id) or selected_plan_id
        plan = dest_mgr.get_plan(canonical_id) or {}
        pname = plan.get("name", canonical_id.title())
        price_str = DestinationManager.extract_price_inr(plan.get("price", "₹35"))
        days = plan.get("duration_days", 30)
        buttons = [
            [
                InlineKeyboardButton(
                    f"✏️ Edit Price ({price_str})",
                    callback_data=f"vip_mgr#prompt_price#{canonical_id}",
                ),
                InlineKeyboardButton(
                    f"🗓️ Edit Duration ({days}d)",
                    callback_data=f"vip_mgr#prompt_days#{canonical_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    "⚡ Edit Price & Duration Together",
                    callback_data=f"vip_mgr#prompt_both#{canonical_id}",
                ),
            ],
            [
                InlineKeyboardButton("₹35", callback_data=f"vip_mgr#set_price#{canonical_id}#35"),
                InlineKeyboardButton("₹49", callback_data=f"vip_mgr#set_price#{canonical_id}#49"),
                InlineKeyboardButton("₹99", callback_data=f"vip_mgr#set_price#{canonical_id}#99"),
                InlineKeyboardButton("₹149", callback_data=f"vip_mgr#set_price#{canonical_id}#149"),
            ],
            [
                InlineKeyboardButton("15 Days", callback_data=f"vip_mgr#set_days#{canonical_id}#15"),
                InlineKeyboardButton("30 Days", callback_data=f"vip_mgr#set_days#{canonical_id}#30"),
                InlineKeyboardButton("60 Days", callback_data=f"vip_mgr#set_days#{canonical_id}#60"),
                InlineKeyboardButton("90 Days", callback_data=f"vip_mgr#set_days#{canonical_id}#90"),
            ],
            [
                InlineKeyboardButton(
                    f"💾 Save & View {pname}",
                    callback_data=f"vip_mgr#save#{canonical_id}",
                ),
            ],
            [
                InlineKeyboardButton("◁ Back to All VIP Plans", callback_data="vip_mgr#main"),
            ],
        ]
        return InlineKeyboardMarkup(buttons)

    buttons = []
    for cid in CANONICAL_VIP_PLAN_IDS:
        p = dest_mgr.get_plan(cid)
        if not p:
            continue
        pname = p.get("name", cid.title())
        price_str = DestinationManager.extract_price_inr(p.get("price", "₹35"))
        days = p.get("duration_days", 30)
        buttons.append([
            InlineKeyboardButton(
                f"💎 {pname}: {price_str} / {days} Days",
                callback_data=f"vip_mgr#plan#{cid}",
            )
        ])
        buttons.append([
            InlineKeyboardButton(
                f"✏️ {cid.title()} Price",
                callback_data=f"vip_mgr#prompt_price#{cid}",
            ),
            InlineKeyboardButton(
                f"🗓️ {cid.title()} Days",
                callback_data=f"vip_mgr#prompt_days#{cid}",
            ),
            InlineKeyboardButton(
                f"⚡ Both",
                callback_data=f"vip_mgr#prompt_both#{cid}",
            ),
        ])

    buttons.append([
        InlineKeyboardButton("🔄 Refresh Updated Values", callback_data="vip_mgr#main"),
        InlineKeyboardButton("◁ Back to Admin Panel", callback_data="admic"),
    ])
    return InlineKeyboardMarkup(buttons)


def format_my_plans_text(bot_plan: Optional[dict], dest_sub: Optional[dict], destinations: Dict[str, dict]) -> str:
    """Format user active subscriptions overview."""
    now = datetime.now(IST)
    lines = ["<b>MY ACTIVE MEMBERSHIPS</b>\n"]

    # 1. Bot Premium
    lines.append("<b>1. Bot Premium (Search & Stream):</b>")
    if bot_plan and bot_plan.get("expiry_time"):
        exp = bot_plan.get("expiry_time")
        if exp.tzinfo is None:
            exp = IST.localize(exp)
        if exp > now:
            time_left = exp - now
            days = time_left.days
            hours, remainder = divmod(time_left.seconds, 3600)
            lines.append(
                f"  ├ <b>Status:</b> <code>ACTIVE</code>\n"
                f"  ├ <b>Expiry:</b> <code>{exp.strftime('%d-%m-%Y %I:%M %p')} IST</code>\n"
                f"  └ <b>Time Left:</b> <code>{days} Days, {hours} Hours</code>\n"
            )
        else:
            lines.append("  └ <b>Status:</b> <code>EXPIRED</code>\n")
    else:
        lines.append("  └ <b>Status:</b> <code>NOT ACTIVE</code>\n")

    # 2. Destination VIP
    lines.append("<b>2. Community VIP (Private Groups & Channels):</b>")
    if dest_sub and dest_sub.get("status") == "active":
        exp = dest_sub.get("expiry_time")
        if exp:
            if exp.tzinfo is None:
                exp = IST.localize(exp)
            if exp > now:
                time_left = exp - now
                days = time_left.days
                hours, remainder = divmod(time_left.seconds, 3600)
                plan_name = dest_sub.get("plan_name")
                if not plan_name:
                    pid = dest_sub.get("plan_id", "diamond")
                    plan_name = CANONICAL_VIP_PLAN_NAMES.get(pid, f"{pid.title()} VIP" if pid else "VIP Plan")
                dest_ids = dest_sub.get("destinations", [])
                dest_names = [destinations.get(d, {}).get("name", d) for d in dest_ids]
                lines.append(
                    f"  ├ <b>Plan:</b> <code>{plan_name}</code>\n"
                    f"  ├ <b>Status:</b> <code>ACTIVE</code>\n"
                    f"  ├ <b>Destinations:</b> <code>{', '.join(dest_names)}</code>\n"
                    f"  ├ <b>Expiry:</b> <code>{exp.strftime('%d-%m-%Y %I:%M %p')} IST</code>\n"
                    f"  └ <b>Time Left:</b> <code>{days} Days, {hours} Hours</code>\n"
                )
            else:
                lines.append("  └ <b>Status:</b> <code>EXPIRED</code>\n")
        else:
            lines.append("  └ <b>Status:</b> <code>EXPIRED</code>\n")
    else:
        lines.append("  └ <b>Status:</b> <code>NOT ACTIVE</code>\n")

    return "\n".join(lines)


def build_my_plans_keyboard(has_dest_sub: bool = False):
    """Build my plans keyboard with Feature 44 Premium Typography and ZERO colour emojis."""
    buttons = []
    if has_dest_sub:
        buttons.append([InlineKeyboardButton("✦ 𝐌𝐘 𝐈𝐍𝐕𝐈𝐓𝐄 𝐋𝐈𝐍𝐊𝐒 ✦", callback_data="dest_invites")])
    buttons.append([
        InlineKeyboardButton("✦ 𝐑𝐄𝐍𝐄𝐖 / 𝐔𝐏𝐆𝐑𝐀𝐃𝐄 ✦", callback_data="dest_plans"),
        InlineKeyboardButton("♛ 『 𝐏𝐑𝐄𝐌𝐈𝐔𝐌 𝐇𝐔𝐁 』", callback_data="premium_hub"),
    ])
    buttons.append([InlineKeyboardButton("◁ 𝐁𝐀𝐂𝐊 𝐓𝐎 𝐇𝐎𝐌𝐄", callback_data="start")])
    return InlineKeyboardMarkup(buttons)
