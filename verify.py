"""
Double-check a car on its own product page before alerting, so you are not pinged for a car you cannot buy.
Runs only for cars that are NEW or BACK IN STOCK (a handful per scan), up to 3 at the same time.
"""
import asyncio
import logging
import re

import scraper
from scraper import DESKTOP_CTX

ADD_BTN = re.compile(r"^\s*(add to cart)\s*$", re.I)
GO_CART = re.compile(r"^\s*(go to cart|view cart)\s*$", re.I)
OOS_RE = re.compile(r"^\s*(notify me|out of stock|sold out|currently unavailable)\s*$", re.I)
UNDELIVERABLE_RE = re.compile(r"not deliverable|undeliverable|not serviceable|cannot be delivered|can.?t be delivered", re.I)


async def _first_visible(loc, limit: int = 10):
    try:
        n = min(await loc.count(), limit)
    except Exception:
        return None
    for i in range(n):
        el = loc.nth(i)
        try:
            if await el.is_visible():
                return el
        except Exception:
            pass
    return None


async def _settle(page, ms: int = 500):
    try:
        await page.wait_for_load_state("networkidle", timeout=3000)   # FirstCry never fully idles; do not wait long
    except Exception:
        pass
    await page.wait_for_timeout(ms)


async def _check_delivery(page):
    """If the product page has a pincode box, enter the pincode so availability is real for your area."""
    try:
        box = page.locator("input[placeholder*='incode' i]:visible").first
        if not await box.count():
            return
        await box.fill(scraper.PINCODE, timeout=2500)
        btn = page.locator("button:visible, a:visible, div[role=button]:visible, span:visible").filter(
            has_text=re.compile(r"^\s*(check|apply)\s*$", re.I)).first
        try:
            await btn.click(timeout=2000)
        except Exception:
            await box.press("Enter")
        await page.wait_for_timeout(1200)
    except Exception:
        pass


class Verifier:
    def __init__(self, ctx, page):
        self.ctx, self.page = ctx, page

    @classmethod
    async def create(cls, browser):
        ctx = await browser.new_context(**DESKTOP_CTX)
        await ctx.route("**/*", scraper._block_junk)
        return cls(ctx, await ctx.new_page())

    async def status(self, item: dict) -> str:
        """'in' (ADD TO CART visible), 'undeliverable', 'out' (notify / out of stock visible) or 'unknown'."""
        page = self.page
        try:
            await page.goto(item["link"], wait_until="domcontentloaded", timeout=30000)
            await _settle(page, 500)
            await _check_delivery(page)
            if await _first_visible(page.get_by_text(ADD_BTN)) or await _first_visible(page.get_by_text(GO_CART)):
                return "in"
            und = await _first_visible(page.get_by_text(UNDELIVERABLE_RE))
            if und is not None:
                try:
                    if len((await und.inner_text()).strip()) <= 80:      # a status line, not FAQ text
                        return "undeliverable"
                except Exception:
                    pass
            if await _first_visible(page.get_by_text(OOS_RE)):
                return "out"
            return "unknown"
        except Exception as e:
            logging.warning(f"[verify] {item.get('id')}: {e}")
            return "unknown"

    async def close(self):
        try:
            await asyncio.wait_for(self.ctx.close(), timeout=10)
        except Exception:
            pass


class VerifierPool:
    def __init__(self, browser, size: int = 3):
        self.browser, self.size, self._v = browser, size, []

    async def verify_many(self, items: list) -> list:
        """Statuses for `items`, in the same order. Non-FirstCry items are 'unknown' (alerted, unverified)."""
        if not items:
            return []
        want = min(self.size, len(items))
        while len(self._v) < want:
            self._v.append(await Verifier.create(self.browser))
        q = asyncio.Queue()
        for v in self._v[:want]:
            q.put_nowait(v)

        async def one(item):
            if item.get("platform") != "FirstCry":
                return "unknown"
            v = await q.get()
            try:
                return await asyncio.wait_for(v.status(item), timeout=45)
            except Exception:
                return "unknown"
            finally:
                q.put_nowait(v)

        return list(await asyncio.gather(*[one(i) for i in items]))

    async def close(self):
        for v in self._v:
            await v.close()
        self._v = []
