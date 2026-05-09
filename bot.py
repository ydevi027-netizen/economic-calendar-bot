#!/usr/bin/env python3
"""
Economic Calendar Telegram Bot
Sumber data: Investing.com (scraping) / ForexFactory API
Fitur:
- 00:00 → Jadwal data ekonomi hari ini
- Real-time → Update saat data rilis
- 23:00 → Rekap harian
- Filter: negara & impact Medium/High
"""

import asyncio
import logging
import os
import json
import re
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
import httpx
from telegram import Bot
from telegram.constants import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from bs4 import BeautifulSoup

# ─── Logging ────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("EcoBot")

# ─── Config ─────────────────────────────────────────────────────────────────
BOT_TOKEN   = os.getenv("BOT_TOKEN", "ISI_TOKEN_BOT_DISINI")
CHAT_ID     = os.getenv("CHAT_ID", "ISI_CHAT_ID_DISINI")   # bisa group/channel/user
TIMEZONE    = ZoneInfo("Asia/Jakarta")                        # WIB

# Negara yang difilter (ISO 2-letter atau kode mata uang)
ALLOWED_COUNTRIES = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD", "CNY", "IDR"}

# Impact yang ditampilkan
ALLOWED_IMPACT = {"medium", "high"}

# Interval cek data rilis (menit)
CHECK_INTERVAL_MINUTES = 5

# ─── Emoji helpers ──────────────────────────────────────────────────────────
IMPACT_EMOJI = {"high": "🔴", "medium": "🟡", "low": "🟢"}
FLAG = {
    "USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "JPY": "🇯🇵",
    "AUD": "🇦🇺", "CAD": "🇨🇦", "CHF": "🇨🇭", "NZD": "🇳🇿",
    "CNY": "🇨🇳", "IDR": "🇮🇩", "KRW": "🇰🇷", "SGD": "🇸🇬",
}

def flag(currency: str) -> str:
    return FLAG.get(currency.upper(), "🏳️")

# ─── ForexFactory Scraper ────────────────────────────────────────────────────
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

async def fetch_forexfactory(target_date: date) -> list[dict]:
    """Ambil data dari ForexFactory untuk tanggal tertentu."""
    url = f"https://www.forexfactory.com/calendar?day={target_date.strftime('%b%d.%Y').lower()}"
    log.info("Fetching %s", url)

    async with httpx.AsyncClient(headers=HEADERS, timeout=30, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    table = soup.find("table", class_="calendar__table")
    if not table:
        log.warning("Tabel tidak ditemukan di ForexFactory")
        return []

    events = []
    current_time_str = ""

    for row in table.find_all("tr", class_=re.compile(r"calendar__row")):
        # Skip header
        if "calendar__row--day-breaker" in row.get("class", []):
            continue

        # Waktu (kadang kosong jika lanjutan dari baris sebelumnya)
        time_td = row.find("td", class_="calendar__time")
        if time_td:
            t = time_td.get_text(strip=True)
            if t:
                current_time_str = t  # contoh: "8:30am"

        # Mata uang
        cur_td = row.find("td", class_="calendar__currency")
        currency = cur_td.get_text(strip=True) if cur_td else ""

        # Impact
        impact_td = row.find("td", class_="calendar__impact")
        impact = ""
        if impact_td:
            span = impact_td.find("span")
            if span:
                cls = " ".join(span.get("class", []))
                if "high" in cls:
                    impact = "high"
                elif "medium" in cls:
                    impact = "medium"
                elif "low" in cls:
                    impact = "low"

        # Nama event
        event_td = row.find("td", class_="calendar__event")
        event_name = ""
        if event_td:
            title_span = event_td.find("span", class_="calendar__event-title")
            event_name = title_span.get_text(strip=True) if title_span else event_td.get_text(strip=True)

        # Actual / Forecast / Previous
        actual_td   = row.find("td", class_="calendar__actual")
        forecast_td = row.find("td", class_="calendar__forecast")
        previous_td = row.find("td", class_="calendar__previous")

        actual   = actual_td.get_text(strip=True)   if actual_td   else ""
        forecast = forecast_td.get_text(strip=True) if forecast_td else ""
        previous = previous_td.get_text(strip=True) if previous_td else ""

        # Filter
        if not currency or not event_name:
            continue
        if currency.upper() not in ALLOWED_COUNTRIES:
            continue
        if impact not in ALLOWED_IMPACT:
            continue

        # Parse waktu → datetime WIB
        event_dt = parse_ff_time(current_time_str, target_date)

        events.append({
            "time_str": current_time_str,
            "datetime": event_dt,
            "currency": currency.upper(),
            "impact": impact,
            "event": event_name,
            "actual": actual,
            "forecast": forecast,
            "previous": previous,
            "released": bool(actual),
        })

    log.info("Ditemukan %d event (filtered)", len(events))
    return events


def parse_ff_time(time_str: str, base_date: date) -> datetime | None:
    """
    Konversi waktu ForexFactory (ET) ke WIB.
    ForexFactory menggunakan Eastern Time (UTC-4 saat DST, UTC-5 normal).
    WIB = UTC+7
    """
    if not time_str or time_str.lower() in ("all day", "tentative"):
        return None
    try:
        # Bersihkan
        ts = time_str.strip().lower().replace("\xa0", "")
        fmt = "%I:%M%p" if ":" in ts else "%I%p"
        naive = datetime.strptime(ts, fmt).replace(
            year=base_date.year, month=base_date.month, day=base_date.day
        )
        # Asumsikan ET = UTC-4 (DST aktif Apr-Nov)
        # Konversi ke WIB (UTC+7): tambah 11 jam
        wib = naive + timedelta(hours=11)
        return wib.replace(tzinfo=TIMEZONE)
    except Exception:
        return None


# ─── State ──────────────────────────────────────────────────────────────────
class BotState:
    def __init__(self):
        self.today_events: list[dict] = []
        self.last_fetch_date: date | None = None
        self.sent_release_ids: set = set()

    def reset_for_new_day(self, new_events: list[dict], today: date):
        self.today_events = new_events
        self.last_fetch_date = today
        self.sent_release_ids = set()

    def event_id(self, ev: dict) -> str:
        return f"{ev['currency']}_{ev['event']}_{ev['time_str']}"


state = BotState()

# ─── Message Formatters ──────────────────────────────────────────────────────
def fmt_schedule_message(events: list[dict], target_date: date) -> str:
    """Format pesan jadwal pagi (00:00)."""
    today_str = target_date.strftime("%A, %d %B %Y")
    lines = [
        f"📅 *JADWAL DATA EKONOMI*",
        f"_{today_str} (WIB)_",
        f"━━━━━━━━━━━━━━━━━━━━",
        "",
    ]

    if not events:
        lines.append("_Tidak ada data ekonomi medium/high impact hari ini._")
        return "\n".join(lines)

    # Group by currency
    by_currency: dict[str, list] = {}
    for ev in sorted(events, key=lambda x: (x["time_str"] or "99:99", x["currency"])):
        by_currency.setdefault(ev["currency"], []).append(ev)

    for cur, evs in sorted(by_currency.items()):
        lines.append(f"{flag(cur)} *{cur}*")
        for ev in evs:
            impact_icon = IMPACT_EMOJI.get(ev["impact"], "⚪")
            time_disp   = ev["time_str"] or "Tentative"
            fc = f"  Forecast: `{ev['forecast']}`" if ev["forecast"] else ""
            prev = f"  Prev: `{ev['previous']}`" if ev["previous"] else ""
            lines.append(f"  {impact_icon} `{time_disp}` — {ev['event']}")
            if fc:
                lines.append(fc)
            if prev:
                lines.append(prev)
        lines.append("")

    lines += [
        "━━━━━━━━━━━━━━━━━━━━",
        f"🔴 High  🟡 Medium",
        f"Update otomatis saat data rilis ✅",
    ]
    return "\n".join(lines)


def fmt_release_message(ev: dict) -> str:
    """Format pesan saat data rilis."""
    impact_icon = IMPACT_EMOJI.get(ev["impact"], "⚪")
    actual_icon = ""
    if ev["actual"] and ev["forecast"]:
        try:
            a = float(re.sub(r"[^0-9.\-]", "", ev["actual"]))
            f = float(re.sub(r"[^0-9.\-]", "", ev["forecast"]))
            actual_icon = "📈" if a >= f else "📉"
        except Exception:
            actual_icon = "📊"
    else:
        actual_icon = "📊"

    lines = [
        f"{actual_icon} *DATA RILIS!*",
        f"",
        f"{flag(ev['currency'])} *{ev['currency']}* {impact_icon}",
        f"📌 {ev['event']}",
        f"",
        f"✅ Actual   : `{ev['actual'] or 'N/A'}`",
        f"🎯 Forecast : `{ev['forecast'] or 'N/A'}`",
        f"⏮️ Previous : `{ev['previous'] or 'N/A'}`",
        f"",
        f"🕐 _{ev['time_str']} ET | {datetime.now(TIMEZONE).strftime('%H:%M')} WIB_",
    ]
    return "\n".join(lines)


def fmt_recap_message(events: list[dict], target_date: date) -> str:
    """Format pesan rekap malam (23:00)."""
    today_str = target_date.strftime("%d %B %Y")
    released = [ev for ev in events if ev["released"]]
    pending  = [ev for ev in events if not ev["released"]]

    lines = [
        f"📋 *REKAP DATA EKONOMI*",
        f"_{today_str} (WIB)_",
        f"━━━━━━━━━━━━━━━━━━━━",
        "",
    ]

    if released:
        lines.append("✅ *SUDAH RILIS*")
        for ev in released:
            impact_icon = IMPACT_EMOJI.get(ev["impact"], "⚪")
            vs = ""
            if ev["actual"] and ev["forecast"]:
                try:
                    a = float(re.sub(r"[^0-9.\-]", "", ev["actual"]))
                    f = float(re.sub(r"[^0-9.\-]", "", ev["forecast"]))
                    vs = "📈 Beat" if a >= f else "📉 Miss"
                except Exception:
                    vs = ""
            lines.append(
                f"  {flag(ev['currency'])} {impact_icon} {ev['event']}\n"
                f"    Actual: `{ev['actual']}` | Forecast: `{ev['forecast'] or '-'}` {vs}"
            )
        lines.append("")

    if pending:
        lines.append("⏳ *BELUM RILIS*")
        for ev in pending:
            impact_icon = IMPACT_EMOJI.get(ev["impact"], "⚪")
            lines.append(
                f"  {flag(ev['currency'])} {impact_icon} {ev['event']} — `{ev['time_str'] or 'Tentative'}`"
            )
        lines.append("")

    if not released and not pending:
        lines.append("_Tidak ada data ekonomi hari ini._")

    lines += [
        "━━━━━━━━━━━━━━━━━━━━",
        f"Total: {len(released)} rilis • {len(pending)} pending",
        f"Jadwal besok dikirim jam 00:00 WIB 🌙",
    ]
    return "\n".join(lines)


# ─── Scheduled Jobs ──────────────────────────────────────────────────────────
bot = Bot(token=BOT_TOKEN)

async def job_morning_schedule():
    """00:00 — Kirim jadwal hari ini."""
    today = datetime.now(TIMEZONE).date()
    log.info("[JOB] Morning schedule for %s", today)
    try:
        events = await fetch_forexfactory(today)
        state.reset_for_new_day(events, today)
        msg = fmt_schedule_message(events, today)
        await bot.send_message(chat_id=CHAT_ID, text=msg, parse_mode=ParseMode.MARKDOWN)
        log.info("[JOB] Jadwal terkirim (%d events)", len(events))
    except Exception as e:
        log.error("[JOB] morning_schedule error: %s", e)


async def job_realtime_check():
    """Setiap N menit — cek apakah ada data baru yang rilis."""
    if not state.today_events:
        return

    today = datetime.now(TIMEZONE).date()

    # Refresh data dari website
    try:
        fresh = await fetch_forexfactory(today)
    except Exception as e:
        log.warning("[JOB] realtime_check fetch error: %s", e)
        return

    # Update state
    state.today_events = fresh

    # Cari yang baru rilis dan belum dikirim notifnya
    for ev in fresh:
        eid = state.event_id(ev)
        if ev["released"] and eid not in state.sent_release_ids:
            state.sent_release_ids.add(eid)
            msg = fmt_release_message(ev)
            try:
                await bot.send_message(chat_id=CHAT_ID, text=msg, parse_mode=ParseMode.MARKDOWN)
                log.info("[JOB] Release notif terkirim: %s", ev["event"])
                await asyncio.sleep(1)  # throttle
            except Exception as e:
                log.error("[JOB] send release error: %s", e)


async def job_evening_recap():
    """23:00 — Kirim rekap hari ini."""
    today = datetime.now(TIMEZONE).date()
    log.info("[JOB] Evening recap for %s", today)

    # Refresh sekali lagi buat pastiin data terbaru
    try:
        events = await fetch_forexfactory(today)
        state.today_events = events
    except Exception as e:
        log.warning("[JOB] Recap fetch error, pakai state: %s", e)
        events = state.today_events

    try:
        msg = fmt_recap_message(events, today)
        await bot.send_message(chat_id=CHAT_ID, text=msg, parse_mode=ParseMode.MARKDOWN)
        log.info("[JOB] Rekap terkirim")
    except Exception as e:
        log.error("[JOB] evening_recap send error: %s", e)


# ─── Main ────────────────────────────────────────────────────────────────────
async def main():
    log.info("Bot starting...")

    # Test koneksi bot
    me = await bot.get_me()
    log.info("Bot: @%s (%s)", me.username, me.full_name)

    # Pre-load data hari ini (biar langsung ready)
    today = datetime.now(TIMEZONE).date()
    try:
        events = await fetch_forexfactory(today)
        state.reset_for_new_day(events, today)
        log.info("Pre-loaded %d events for today", len(events))
    except Exception as e:
        log.warning("Pre-load failed: %s", e)

    # Scheduler
    scheduler = AsyncIOScheduler(timezone=TIMEZONE)

    # 00:00 — Jadwal harian
    scheduler.add_job(
        job_morning_schedule,
        CronTrigger(hour=0, minute=0, timezone=TIMEZONE),
        id="morning_schedule",
        replace_existing=True,
    )

    # Setiap N menit — cek real-time release
    scheduler.add_job(
        job_realtime_check,
        "interval",
        minutes=CHECK_INTERVAL_MINUTES,
        id="realtime_check",
        replace_existing=True,
    )

    # 23:00 — Rekap harian
    scheduler.add_job(
        job_evening_recap,
        CronTrigger(hour=23, minute=0, timezone=TIMEZONE),
        id="evening_recap",
        replace_existing=True,
    )

    scheduler.start()
    log.info("Scheduler started. Jobs: morning@00:00, check@every%dmin, recap@23:00", CHECK_INTERVAL_MINUTES)

    # Kirim pesan startup ke chat
    try:
        await bot.send_message(
            chat_id=CHAT_ID,
            text=(
                "🤖 *Economic Calendar Bot aktif!*\n\n"
                "📅 Jadwal dikirim setiap jam `00:00` WIB\n"
                "📊 Update real-time saat data rilis\n"
                f"📋 Rekap harian jam `23:00` WIB\n\n"
                f"Filter aktif: {' '.join(flag(c)+c for c in sorted(ALLOWED_COUNTRIES))}\n"
                f"Impact: 🔴 High • 🟡 Medium"
            ),
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as e:
        log.warning("Startup message failed: %s", e)

    # Keep alive
    try:
        while True:
            await asyncio.sleep(60)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()
        log.info("Bot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
