"""Pool — 118 اکانت، 4 شیفت مساوی، همیشه متصل"""
import asyncio
import random
import time as _time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import Config
from models import database as db
from models.database import purge_account, is_fatal_session_error
from core.engine import make_client


class _RateLimiter:
    def __init__(self):
        self._cooldown = {}
    def allow(self, phone):
        return _time.time() >= self._cooldown.get(phone, 0)
    def reward(self, phone):
        self._cooldown[phone] = _time.time() + random.uniform(0.8, 1.5)
    def penalty(self, phone, seconds):
        self._cooldown[phone] = _time.time() + max(seconds, 1.0)


RATE = _RateLimiter()


class ClientPool:
    def __init__(self):
        self.clients = {}
        self.all_phones = []
        self.num_shifts = self._load_num_shifts()
        self.shifts = {i: [] for i in range(1, self.num_shifts + 1)}
        self.active_shift = 1   # 0 = همه شیفت‌ها با هم
        self.lock = asyncio.Lock()
        self._initialized = False
        self.blacklist = set()          # فقط اکانت‌های بدون session
        self.errors = {}                # phone -> آخرین دلیل شکست اتصال
        self._retry_after = {}          # phone -> زمانی که اجازه تلاش مجدد داریم
        self._bg = set()
        self.ready = asyncio.Event()    # بعد از پایان init ست میشه

    @staticmethod
    def _load_num_shifts() -> int:
        try:
            v = int(db.get_setting("num_shifts", 0) or 0)
            if 1 <= v <= 20:
                return v
        except Exception:
            pass
        n = getattr(Config, "NUM_SHIFTS", 4)
        return max(1, min(n, 20))

    def set_num_shifts(self, n: int):
        """تعداد شیفت‌ها رو تغییر میده و pool رو rebuild میکنه."""
        n = max(1, min(n, 20))
        self.num_shifts = n
        db.set_setting("num_shifts", n)
        # buckets جدید بساز — اکانت‌های اضافه رو به کم‌جمعیت‌ترین شیفت بده
        new_buckets = {i: [] for i in range(1, n + 1)}
        for phone in self.all_phones:
            # پیدا کردن شیفت قبلی از self.shifts
            old_shift = None
            for sh, phones in self.shifts.items():
                if phone in phones:
                    old_shift = sh
                    break
            if old_shift and old_shift <= n:
                new_buckets[old_shift].append(phone)
            else:
                # اکانت‌های بیرون از بازه → کم‌جمعیت‌ترین
                k = min(new_buckets, key=lambda x: len(new_buckets[x]))
                new_buckets[k].append(phone)
                db.update_account_shift(phone, str(k))
        self.shifts = new_buckets
        # active_shift رو اصلاح کن اگه از محدوده خارج شد
        if self.active_shift not in (0, *range(1, n + 1)):
            self.active_shift = 1
            db.set_setting("active_shift", 1)

    async def init(self):
        if self._initialized:
            return
        async with self.lock:
            if self._initialized:
                return
            self._initialized = True

            self.num_shifts = self._load_num_shifts()
            accounts = db.get_all_accounts()
            # ═══ Skip dead accounts ═══
            accounts = [a for a in accounts if a.get("status") != "dead"]
            if not accounts:
                self.ready.set()
                return

            # شیفت‌ها از ستون shift دیتابیس خونده میشن
            valid = set(str(i) for i in range(1, self.num_shifts + 1))
            buckets = {i: [] for i in range(1, self.num_shifts + 1)}
            for a in accounts:
                sh = str(a.get("shift") or "")
                if sh in valid:
                    buckets[int(sh)].append(a["phone"])
            for a in accounts:
                if not any(a["phone"] in v for v in buckets.values()):
                    k = min(buckets, key=lambda x: len(buckets[x]))
                    buckets[k].append(a["phone"])
                    db.update_account_shift(a["phone"], str(k))
            self.shifts = buckets
            phones = [p for v in buckets.values() for p in v]
            n = len(phones)
            self.all_phones = phones
            try:
                self.active_shift = int(db.get_setting("active_shift", 1) or 1)
                if self.active_shift not in (0, *range(1, self.num_shifts + 1)):
                    self.active_shift = 1
            except Exception:
                self.active_shift = 1

            db.debug_log("pool", "init", "OK",
                         f"total:{n} shifts:{self.num_shifts} " +
                         " ".join(f"S{k}:{len(v)}" for k, v in self.shifts.items()))

            # اتصال موازی همه
            sem = asyncio.Semaphore(20)
            ok = [0]
            async def one(p):
                async with sem:
                    r = await self._connect_one(p)
                    if r:
                        ok[0] += 1
            tasks = [asyncio.create_task(one(p)) for p in phones]
            await asyncio.gather(*tasks, return_exceptions=True)
            db.debug_log("pool", "init", "DONE", f"connected:{ok[0]}/{n}")
            await asyncio.to_thread(self._safe_sync)
            self.ready.set()   # ← unlock add_account_live waiters

    async def _connect_one(self, phone, force=False):
        if phone in self.blacklist:
            return None
        c = self.clients.get(phone)
        if c is not None and c.is_connected():
            return c
        now = _time.time()
        if not force and self._retry_after.get(phone, 0) > now:
            return None
        try:
            ss = db.get_session(phone)
            if not ss:
                self.blacklist.add(phone)
                raise RuntimeError("session خالیه")
            client = make_client(ss, phone=phone, shared=False)
            await asyncio.wait_for(client.connect(), timeout=25)
            ok = await asyncio.wait_for(client.is_user_authorized(), timeout=10)
            if not ok:
                await client.disconnect()
                raise RuntimeError("session معتبر نیست (unauthorized)")
            self.clients[phone] = client
            self._retry_after.pop(phone, None)
            if self.errors.pop(phone, None) is not None:
                db.update_account_status(phone, "idle", None)
            return client
        except Exception as e:
            reason = f"{type(e).__name__}: {str(e)[:120]}"
            if type(e).__name__ == "InvalidToken":
                reason = "InvalidToken: ENCRYPTION_KEY با کلید زمان ذخیره‌ی session فرق داره"

            # ── خطای مرگبار: session مرده — اکانت رو کلاً پاک کن ──
            if is_fatal_session_error(e):
                db.debug_log("pool", "connect", "FATAL", f"{phone}: {reason} → purging")
                # pool structures رو همین‌جا sync پاک کن (event loop داره)
                self.blacklist.add(phone)
                self.errors.pop(phone, None)
                self._retry_after.pop(phone, None)
                if phone in self.all_phones:
                    self.all_phones.remove(phone)
                for v in self.shifts.values():
                    if phone in v:
                        v.remove(phone)
                # DB delete — بدون pool drop (خودمون بالا انجام دادیم)
                try:
                    db.delete_account(phone)
                    db.debug_log("pool", "purge", "PURGED",
                                 f"{phone} حذف شد — {reason[:120]}")
                except Exception as _de:
                    db.debug_log("pool", "purge", "ERROR",
                                 f"{phone} DB delete fail: {_de}")
                return None

            # ── خطای موقت: retry بعد از ۹۰ ثانیه ──
            self.errors[phone] = reason
            self._retry_after[phone] = now + 90
            db.debug_log("pool", "connect", "ERROR", f"{phone}: {reason}")
            try:
                db.update_account_status(phone, "error", reason)
            except Exception:
                pass
            return None

    async def ensure_connected(self, phones, force=False, limit=10):
        sem = asyncio.Semaphore(limit)

        async def one(p):
            async with sem:
                c = self.clients.get(p)
                if c is not None and c.is_connected():
                    return
                await self._connect_one(p, force=force)

        await asyncio.gather(*(one(p) for p in phones), return_exceptions=True)

    async def activate_shift(self, shift):
        """شیفت رو فعال می‌کنه، اکانت‌هاش رو واقعاً وصل می‌کنه، وضعیت‌ها رو sync می‌کنه و گزارش می‌ده.
        shift=0 یعنی همه شیفت‌ها با هم فعال بشن."""
        self.active_shift = shift
        # ذخیره در DB
        try:
            db.set_setting("active_shift", shift)
        except Exception as e:
            db.debug_log("pool", "activate_shift", "ERROR", f"DB save failed: {e}")
        if shift == 0:
            phones = list(self.all_phones)
        else:
            phones = list(self.shifts.get(shift, []))
        # FIX Bug 2a: semaphore بزرگ‌تر → موازی‌تر → سریع‌تر از timeout 120s
        await self.ensure_connected(phones, force=True, limit=30)
        await asyncio.to_thread(self._safe_sync)
        live = [p for p in phones if self._is_live(p)]
        return {
            "total": len(phones),
            "connected": len(live),
            "errors": {p: self.errors[p] for p in phones if p in self.errors},
        }

    def _is_live(self, phone):
        c = self.clients.get(phone)
        return c is not None and c.is_connected()

    async def get(self, phone):
        c = self.clients.get(phone)
        if c is not None and c.is_connected():
            return c
        return await self._connect_one(phone)

    def active_phones(self):
        """لیست اکانت‌های فعال — اگه شیفت 0 بود همه اکانت‌ها برمیگرده."""
        if self.active_shift == 0:
            return list(self.all_phones)
        return self.shifts.get(self.active_shift, [])

    def swap_cycle(self):
        """چرخش شیفت — اگه حالت همه شیفت‌ها (0) فعاله، چرخش نمیشه."""
        if self.active_shift == 0:
            return 0   # حالت all-shifts: scheduler دست نمیزنه
        self.active_shift = (self.active_shift % self.num_shifts) + 1
        # ذخیره در DB تا بعد از ری‌استارت هم شیفت درست لود بشه
        try:
            db.set_setting("active_shift", self.active_shift)
        except Exception as e:
            db.debug_log("pool", "swap_cycle", "ERROR", f"DB save failed: {e}")
        self.request_status_sync()
        return self.active_shift

    def sync_status(self):
        """اکانت‌های متصلِ شیفت فعال = online، بقیه = idle (استراحت). flood/error دست نمی‌خوره."""
        active = self.all_phones if self.active_shift == 0 else self.shifts.get(self.active_shift, [])
        on  = [p for p in active if self._is_live(p)]
        off = [p for p in self.all_phones if p not in on]
        db.set_status_bulk(on, "online")
        db.set_status_bulk(off, "idle")
        db.debug_log("pool", "sync", "OK",
                     f"shift={self.active_shift} online={len(on)} idle={len(off)}")

    def _safe_sync(self):
        try:
            self.sync_status()
        except Exception as e:
            db.debug_log("pool", "sync", "ERROR", f"{type(e).__name__}: {e}")

    def request_status_sync(self):
        async def job():
            try:
                phones_to_ensure = self.all_phones if self.active_shift == 0 else self.shifts.get(self.active_shift, [])
                await self.ensure_connected(phones_to_ensure)
                await asyncio.to_thread(self._safe_sync)
            except Exception as e:
                db.debug_log("pool", "sync_job", "ERROR", f"{type(e).__name__}: {e}")
        try:
            t = asyncio.get_running_loop().create_task(job())
            self._bg.add(t)
            t.add_done_callback(self._bg.discard)
        except RuntimeError:
            pass

    async def add_account_live(self, phone):
        """اکانت تازه اضافه‌شده رو بر اساس شیفت دیتابیس وارد pool می‌کنه و وصلش می‌کنه.

        اگه pool هنوز در حال init باشه (ready نشده)، تا ۱۸۰ ثانیه صبر می‌کنه.
        در صورت timeout اکانت رو به shifts اضافه می‌کنه ولی drop نمی‌کنه.
        """
        # ─── صبر برای اتمام init — timeout رو بالا بردیم چون init با ۱۰۰+ اکانت
        # ممکنه بیشتر از ۳۰ ثانیه طول بکشه
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=180)
        except asyncio.TimeoutError:
            db.debug_log("pool", "add_account_live", "WARN",
                         f"{phone}: ready timeout — ادامه بدون تضمین init کامل")

        # ─── اطلاعات شیفت رو از DB بخون (نه از حافظه — ممکنه هنوز load نشده باشه)
        row = db.get_account(phone)
        sh_raw = str((row or {}).get("shift") or "1")
        try:
            sh = int(sh_raw)
        except ValueError:
            sh = 1
        # اگه shifts هنوز ساخته نشده یا sh خارج از محدوده‌ست → به شیفت ۱ بزن
        if not self.shifts or sh not in self.shifts:
            sh = 1
            if self.shifts and 1 not in self.shifts:
                sh = next(iter(self.shifts))

        async with self.lock:
            self.blacklist.discard(phone)
            if phone not in self.all_phones:
                self.all_phones.append(phone)
            # از همه buckets حذف کن — جلوگیری از duplicate
            for v in self.shifts.values():
                if phone in v:
                    v.remove(phone)
            # bucket مقصد رو بساز اگه وجود نداره
            if sh not in self.shifts:
                self.shifts[sh] = []
            self.shifts[sh].append(phone)

        # ─── اتصال — force=True تا retry_after رو نادیده بگیره
        client = await self._connect_one(phone, force=True)

        # ─── اگه اولین تلاش fail شد یه retry بعد از ۵ ثانیه
        if client is None:
            await asyncio.sleep(5)
            client = await self._connect_one(phone, force=True)

        is_in_active = (
            self.active_shift == 0
            or sh == self.active_shift
        )

        if is_in_active:
            if client is not None and client.is_connected():
                try:
                    db.set_status_bulk([phone], "online")
                except Exception:
                    pass
            await asyncio.to_thread(self._safe_sync)
        else:
            # شیفت غیرفعال — فقط وضعیت همین اکانت رو idle کن
            try:
                db.update_account_status(phone, "idle", None)
            except Exception:
                pass

        db.debug_log("pool", "add_account_live", "OK" if client else "WARN",
                     f"{phone} shift={sh} active_shift={self.active_shift} "
                     f"connected={client is not None and client.is_connected()}")
        return client

    async def drop(self, phone):
        c = self.clients.pop(phone, None)
        if c:
            try:
                await c.disconnect()
            except Exception:
                pass

    async def close_all(self):
        for c in self.clients.values():
            try:
                await c.disconnect()
            except Exception:
                pass
        self.clients.clear()


POOL = ClientPool()
