"""
Hot Wheels alert bot: watches FirstCry and messages you on Telegram when
  * a car appears that was never seen before  (NEW DROP), or
  * a car that was out of stock is in stock again  (BACK IN STOCK).
It does nothing else: no cart, no login.

It runs as ONE long-lived watcher that scans again and again (instead of starting a new job per check):
  MAX_RUNTIME_MIN=325   -> stops by itself after 5h25 (GitHub jobs are capped at 6h; the next trigger starts a new one)
  MAX_RUNTIME_MIN=0     -> runs forever (use this on a server / in Docker)
"""
import os
import io
import asyncio
import html
import logging
import signal
import threading
import time
from types import SimpleNamespace

from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import RetryAfter

from scraper import fetch_all_stores, launch_browser, fc_reset
from verify import VerifierPool
from db import init_db, is_first_run, mark_seeded, check_item, mark_alerted, mark_missing, mark_out, forget
from persist import persist_db, fingerprint

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")


def _num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


MAX_RUNTIME_MIN = _num("MAX_RUNTIME_MIN", 0)          # 0 = run forever
PAUSE_SECONDS = _num("SCAN_PAUSE_SECONDS", 8)         # rest between the end of one scan and the start of the next
SCAN_TIMEOUT = _num("SCAN_TIMEOUT_SECONDS", 150)      # a scan that takes longer than this is abandoned
PERSIST_EVERY_MIN = _num("PERSIST_EVERY_MIN", 20)     # how often the database is saved to the repo (GitHub only)
HEARTBEAT_HOURS = _num("HEARTBEAT_HOURS", 0)          # >0: send "still watching" every N hours
TEST_COUNT = int(_num("TEST_COUNT", 0))               # >0: send N sample alerts once and exit (database untouched)
VERIFY = os.getenv("VERIFY", "1") != "0"              # double-check each car on its product page before alerting
MAX_CANDIDATES = 30                                   # alerts per scan; any extra cars are handled by the next scan
NOTIFY_START = os.getenv("NOTIFY_START") == "1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

HEADINGS = {
    "new": "🆕 <b>NEW HOT WHEELS DROP!</b>",
    "restock": "🔁 <b>BACK IN STOCK!</b>",
    "test": "🧪 <b>TEST ALERT</b> (sample only)",
}


# --------------------------------------------------------------------------- telegram
async def _tg(call, **kw):
    """Call a Telegram method; wait and retry once if Telegram says 'slow down'."""
    try:
        return await call(**kw)
    except RetryAfter as e:
        await asyncio.sleep(float(e.retry_after) + 1)
        return await call(**kw)


async def send_text(bot: Bot, text: str):
    try:
        await _tg(bot.send_message, chat_id=TELEGRAM_CHAT_ID, text=text, parse_mode=ParseMode.HTML,
                  disable_web_page_preview=True)
    except Exception as e:
        logging.error(f"Telegram send failed: {e}")


async def send_alert(bot: Bot, item: dict, kind: str, status: str) -> bool:
    title = html.escape(item.get("title", "Hot Wheels"))
    price = html.escape(item.get("price", "Check price"))
    link = html.escape(item.get("link", ""), quote=True)
    check = "✅ Confirmed on the product page" if status == "in" else "⚠️ Listing says in stock (product page not checked)"
    message = (
        f"{HEADINGS.get(kind, HEADINGS['new'])}\n\n"
        f"🏎️ {title}\n"
        f"🏬 {html.escape(item.get('platform', 'Store'))}   💰 {price}\n"
        f"{check}\n\n"
        f"🔗 <a href='{link}'><b>Open this car &amp; buy now</b></a>"
    )
    if item.get("image"):
        try:
            await _tg(bot.send_photo, chat_id=TELEGRAM_CHAT_ID, photo=item["image"], caption=message,
                      parse_mode=ParseMode.HTML)
            return True
        except Exception as e:
            logging.warning(f"Photo send failed, falling back to text: {e}")
    try:
        await _tg(bot.send_message, chat_id=TELEGRAM_CHAT_ID, text=message, parse_mode=ParseMode.HTML)
        return True
    except Exception as e:
        logging.error(f"Failed to send alert: {e}")
        return False


# --------------------------------------------------------------------------- one scan's worth of work
async def process(bot: Bot, pool: VerifierPool, items: list, ok_platforms: set, state) -> int:
    """Compare a scan with what we remember; alert for NEW and BACK-IN-STOCK cars. Returns alerts sent."""
    seen = {pf: set() for pf in ok_platforms}
    candidates = []
    for item in items:
        platform, prod_id, title = item.get("platform"), item.get("id"), item.get("title")
        if not platform or not prod_id or not title:
            continue
        key = f"{platform}_{prod_id}"
        item["key"] = key
        seen.setdefault(platform, set()).add(key)
        kind = check_item(key, platform, title, item.get("link", ""))
        if kind and not state.first_run:
            candidates.append((item, kind))
    for pf in ok_platforms:
        mark_missing(pf, seen.get(pf, set()))

    if state.first_run:
        if items:
            mark_seeded()
            state.first_run = False
            await send_text(bot, f"✅ Hot Wheels alert bot is live. Watching {len(items)} in-stock cars right now. "
                                 f"You'll get a message for every new drop and every car that comes back in stock.")
        return 0

    for item, _ in candidates[MAX_CANDIDATES:]:
        forget(item["key"])                           # picked up as new by the very next scan
    candidates = candidates[:MAX_CANDIDATES]
    if not candidates:
        return 0

    statuses = await pool.verify_many([c[0] for c in candidates]) if VERIFY else ["unknown"] * len(candidates)
    sent = 0
    for (item, kind), status in zip(candidates, statuses):
        key = item["key"]
        if status in ("out", "undeliverable"):
            mark_out(key, hold_seconds=60)            # the listing was wrong; look again in a minute, alert if it is real
            logging.info(f"Skipped {item['title'][:50]}: product page says {status}")
            continue
        if await send_alert(bot, item, kind, status):
            mark_alerted(key)
            sent += 1
            logging.info(f"ALERT ({kind}): {item['title'][:60]}")
        else:
            forget(key)                               # could not send: try again on the next scan
        await asyncio.sleep(0.4)
    return sent


async def run_test(bot: Bot, p, browser):
    """Manual test: send N sample alerts for cars that are in stock right now. Changes nothing."""
    items, ok = await fetch_all_stores(p, browser)
    logging.info(f"TEST: {len(items)} in-stock cars found")
    picked = items[:TEST_COUNT]
    pool = VerifierPool(browser)
    try:
        statuses = await pool.verify_many(picked) if VERIFY else ["unknown"] * len(picked)
    finally:
        await pool.close()
    for item, status in zip(picked, statuses):
        await send_alert(bot, item, "test", status)
        await asyncio.sleep(0.4)
    if not picked:
        await send_text(bot, "🧪 Test: the scan found no in-stock cars (or FirstCry blocked the bot). Check the run log.")


# --------------------------------------------------------------------------- the watcher
async def nap(stop: asyncio.Event, seconds: float, t_end=None):
    """Sleep, but wake up early for a stop signal and never sleep past the planned end of the run."""
    if t_end:
        seconds = min(seconds, t_end - time.monotonic())
    if seconds <= 0:
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def watch(bot: Bot, state, stop: asyncio.Event, t_end):
    loop = asyncio.get_running_loop()
    fails = cycles = alerts_total = 0
    warned_blocked = False
    last_fp, last_persist, last_beat = fingerprint(), time.monotonic(), time.monotonic()

    while not stop.is_set() and not (t_end and time.monotonic() >= t_end):
        restart = False
        async with launch_browser() as (p, browser):
            await fc_reset()
            pool = VerifierPool(browser)
            try:
                while not restart:
                    if stop.is_set() or (t_end and time.monotonic() >= t_end):
                        return
                    t0 = time.monotonic()
                    try:
                        items, ok = await asyncio.wait_for(fetch_all_stores(p, browser), timeout=SCAN_TIMEOUT)
                    except Exception as e:
                        logging.warning(f"scan failed: {type(e).__name__}: {e}")
                        items, ok = [], set()

                    if not ok:
                        fails += 1
                        logging.warning(f"scan #{cycles + 1} unusable (failure {fails} in a row)")
                        if fails >= 10 and not warned_blocked:
                            warned_blocked = True
                            await send_text(bot, "⚠️ I can't read FirstCry right now (blocked, or the page changed). "
                                                 "Still retrying with longer pauses; you'll get a message when it works again.")
                        if fails % 3 == 0:
                            restart = True                 # fresh browser
                        else:
                            await nap(stop, min(300, 10 * 2 ** min(fails, 5)), t_end)
                        continue

                    if warned_blocked:
                        warned_blocked = False
                        await send_text(bot, "✅ FirstCry is readable again. Back to normal.")
                    fails = 0
                    sent = await process(bot, pool, items, ok, state)
                    cycles += 1
                    alerts_total += sent
                    logging.info(f"scan #{cycles} ok in {time.monotonic() - t0:.1f}s | in stock {len(items)} | alerts {sent}")

                    now = time.monotonic()
                    if PERSIST_EVERY_MIN and now - last_persist >= PERSIST_EVERY_MIN * 60:
                        last_persist = now
                        fp = fingerprint()
                        if fp != last_fp and await loop.run_in_executor(None, persist_db):
                            last_fp = fp
                    if HEARTBEAT_HOURS and now - last_beat >= HEARTBEAT_HOURS * 3600:
                        last_beat = now
                        await send_text(bot, f"💓 Still watching FirstCry. {cycles} scans so far, {alerts_total} alerts sent.")
                    await nap(stop, PAUSE_SECONDS, t_end)
            finally:
                await pool.close()
                await fc_reset()


async def main():
    init_db()
    bot = Bot(token=TELEGRAM_BOT_TOKEN)

    if TEST_COUNT:
        async with launch_browser() as (p, browser):
            await run_test(bot, p, browser)
        return

    state = SimpleNamespace(first_run=is_first_run())
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)        # a cancelled job stops cleanly and the database still gets saved
        except (NotImplementedError, RuntimeError):
            pass
    t_end = time.monotonic() + MAX_RUNTIME_MIN * 60 if MAX_RUNTIME_MIN else None
    if NOTIFY_START:
        await send_text(bot, "👀 Watcher started.")
    logging.info(f"Watcher started. Runs for {MAX_RUNTIME_MIN or 'unlimited'} min, pause {PAUSE_SECONDS}s between scans.")

    launch_failures = 0
    while not stop.is_set() and not (t_end and time.monotonic() >= t_end):
        try:
            await watch(bot, state, stop, t_end)
            break
        except Exception as e:
            launch_failures += 1
            logging.error(f"watcher crashed ({launch_failures}): {type(e).__name__}: {e}")
            if launch_failures >= 5:
                await send_text(bot, f"⚠️ The watcher stopped after repeated errors: {html.escape(str(e)[:200])}. "
                                     f"It will be restarted by the next trigger.")
                break
            await nap(stop, 20, t_end)
    persist_db()                                          # final save (GitHub only)
    logging.info("Watcher finished.")


def _force_exit():
    logging.error("Watchdog: run overran its time limit, forcing exit so the workflow can finish cleanly.")
    os._exit(0)


if __name__ == "__main__":
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ Telegram credentials missing from environment variables!")
        raise SystemExit(1)
    if MAX_RUNTIME_MIN and not TEST_COUNT:
        timer = threading.Timer(MAX_RUNTIME_MIN * 60 + 240, _force_exit)   # only if something hangs past the planned end
        timer.daemon = True
        timer.start()
    elif TEST_COUNT:
        timer = threading.Timer(300, _force_exit)
        timer.daemon = True
        timer.start()
    asyncio.run(main())
