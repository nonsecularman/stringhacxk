#!/usr/bin/env python3
import asyncio
import html
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

import aiohttp
from telethon import TelegramClient
from telethon.errors import (
    AuthKeyUnregisteredError,
    FloodWaitError,
    FreshResetAuthorisationForbiddenError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.account import (
    GetAuthorizationsRequest,
    ResetAuthorizationRequest,
)
from telethon.tl.functions.auth import ResetAuthorizationsRequest

from storage import make_store

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "15"))
START_DELAY = int(os.getenv("START_DELAY", "6"))
MAX_LIST = 15

BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
EVIDENCE = Path("intruders.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger("bot")

accounts = {}
clients = {}
tasks = {}
HTTP = None
store = make_store()
_dirty = False


class SessionDead(Exception):
    pass


# ───────────────────────── STORAGE ────────────────────────
async def load_data():
    try:
        data = await store.load()
    except Exception as e:
        log.warning("load fail: %s", e)
        return
    for phone, st in data.items():
        accounts[phone] = st
    log.info("loaded %d account(s)", len(accounts))


def save_data():
    global _dirty
    _dirty = True


async def saver():
    global _dirty
    while True:
        await asyncio.sleep(2)
        if not _dirty:
            continue
        _dirty = False
        try:
            await store.save(accounts)
        except Exception as e:
            log.warning("save fail: %s", e)
            _dirty = True


def evidence(lines, note):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with EVIDENCE.open("a", encoding="utf-8") as f:
            for a in lines:
                f.write(f"[{stamp}] {note} | {a.device_model} | {a.platform} "
                        f"{a.system_version} | {a.ip} | {a.country} | {a.hash}\n")
    except Exception:
        pass


# ───────────────────────── BOT API ────────────────────────
async def api(method, **params):
    try:
        async with HTTP.post(f"{BASE}/{method}", json=params,
                             timeout=aiohttp.ClientTimeout(total=40)) as r:
            return await r.json()
    except Exception as e:
        log.warning("api %s fail: %s", method, e)
        return {"ok": False}


def btn(text, data):
    return {"text": text, "callback_data": data}


async def send(chat, text, kb=None):
    r = await api("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
                  disable_web_page_preview=True,
                  reply_markup={"inline_keyboard": kb} if kb else None)
    return r.get("result", {}).get("message_id")


async def edit(chat, msg_id, text, kb=None):
    await api("editMessageText", chat_id=chat, message_id=msg_id, text=text,
              parse_mode="HTML", disable_web_page_preview=True,
              reply_markup={"inline_keyboard": kb} if kb else None)


# ───────────────────────── TELETHON ───────────────────────
def clean(raw):
    s = "".join(str(raw).split())
    for p in ("SESSION:", "session:", "Session:"):
        if s.startswith(p):
            s = s[len(p):]
    return s.strip("\"'` ")


async def get_client(phone):
    c = clients.get(phone)
    if c and c.is_connected():
        return c
    st = accounts.get(phone)
    if not st:
        raise KeyError(phone)
    c = TelegramClient(StringSession(st["session"]), API_ID, API_HASH,
                       device_model="X-Bot", system_version="3.0")
    await c.connect()
    if not await c.is_user_authorized():
        raise SessionDead()
    clients[phone] = c
    return c


async def drop_client(phone):
    c = clients.pop(phone, None)
    if c:
        try:
            await c.disconnect()
        except Exception:
            pass


async def fetch_auths(phone):
    c = await get_client(phone)
    try:
        res = await c(GetAuthorizationsRequest())
        return res.authorizations
    except AuthKeyUnregisteredError:
        raise SessionDead()


async def nuke(phone, reason):
    c = await get_client(phone)
    st = accounts.get(phone) or {"whitelist": []}

    try:
        await c(ResetAuthorizationsRequest())
        log.info("bulk reset %s (%s)", phone, reason)
    except FloodWaitError as e:
        await asyncio.sleep(e.seconds + 2)
    except FreshResetAuthorisationForbiddenError:
        log.info("fresh session - per-hash try %s", phone)
    except AuthKeyUnregisteredError:
        raise SessionDead()
    except Exception as e:
        log.warning("bulk reset fail %s: %s", phone, e)

    for _ in range(3):
        await asyncio.sleep(1.5)
        try:
            auths = await fetch_auths(phone)
        except SessionDead:
            raise
        foreign = [a for a in auths
                   if not a.current and a.hash not in st["whitelist"]]
        if not foreign:
            return True
        for a in foreign:
            try:
                await c(ResetAuthorizationRequest(hash=a.hash))
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds + 2)
            except FreshResetAuthorisationForbiddenError:
                return False
            except Exception as e:
                log.warning("kill %s fail: %s", a.hash, e)
    return False


def fmt_auth(a):
    try:
        when = a.date_created.strftime("%d-%m %H:%M")
    except Exception:
        when = "?"
    return (f"• {html.escape(str(a.device_model or '?'))} | "
            f"{html.escape(str(a.platform or '?'))} | "
            f"{html.escape(str(a.ip))} {html.escape(str(a.country or ''))} | {when}")


# ───────────────────────── PANEL ──────────────────────────
async def show_panel(chat, phone, msg_id=None):
    st = accounts.get(phone)
    if not st:
        return
    try:
        auths = await fetch_auths(phone)
    except SessionDead:
        await mark_dead(phone)
        return
    except Exception as e:
        await send(chat, f"⚠️ Fetch fail: <code>{html.escape(str(e))}</code>")
        return

    foreign = [a for a in auths if not a.current]
    head = (f"👤 <b>{html.escape(st.get('name') or '?')}</b> "
            f"<code>{html.escape(phone)}</code>\n"
            f"uid: <code>{st.get('uid')}</code>\n"
            f"Active logins: <b>{len(foreign)}</b> | Auto: "
            f"<b>{'ON' if st.get('auto') else 'OFF'}</b>\n")

    rows, lines = [], []
    for a in foreign[:MAX_LIST]:
        lines.append(fmt_auth(a))
        rows.append([btn(f"❌ {str(a.device_model or '?')[:20]} / {a.country or a.ip}",
                         f"k:{phone}:{a.hash}")])

    body = head + ("\n" + "\n".join(lines) if lines else "\n— koi login nahi —")
    rows.append([btn("🔁 Refresh", f"r:{phone}"),
                 btn("🔪 Kill ALL", f"ka:{phone}")])
    rows.append([btn("✅ Keep all (whitelist)", f"kp:{phone}")])
    rows.append([btn("🛑 Auto OFF" if st.get("auto") else "▶️ Auto ON",
                     f"ao:{phone}" if st.get("auto") else f"an:{phone}")])
    rows.append([btn("🗑 Remove account", f"rm:{phone}")])

    if msg_id:
        await edit(chat, msg_id, body, rows)
    else:
        await send(chat, body, rows)


async def mark_dead(phone):
    st = accounts.get(phone)
    if st:
        st["auto"] = False
    await drop_client(phone)
    save_data()
    await send(OWNER_ID,
               f"❌ <b>Session dead</b>: <code>{html.escape(phone)}</code>\n"
               f"Real user ne 'terminate all' dabaya ya session revoke hua.\n"
               f"Naya session string bhejo.",
               [[btn("🗑 Remove", f"rm:{phone}")]])


# ───────────────────────── MONITOR ────────────────────────
async def monitor(phone):
    log.info("monitor start %s", phone)
    while True:
        st = accounts.get(phone)
        if not st or not st.get("auto"):
            log.info("monitor stop %s", phone)
            return
        await asyncio.sleep(CHECK_INTERVAL)
        try:
            auths = await fetch_auths(phone)
        except SessionDead:
            await mark_dead(phone)
            return
        except Exception as e:
            log.warning("monitor fetch %s: %s", phone, e)
            continue

        live = {a.hash for a in auths}
        st["whitelist"] = [h for h in st["whitelist"] if h in live]

        foreign = [a for a in auths
                   if not a.current and a.hash not in st["whitelist"]]
        if not foreign:
            save_data()
            continue

        evidence(foreign, f"INTRUDER {phone}")

        if time.time() - st.get("_alert_ts", 0) > 600:
            st["_alert_ts"] = time.time()
            save_data()
            await send(OWNER_ID,
                       f"🚨 <b>Naya login</b> — <code>{html.escape(phone)}</code>\n"
                       + "\n".join(fmt_auth(a) for a in foreign)
                       + "\n\nTerminate kar raha hoon.")

        try:
            ok = await nuke(phone, "intruder")
        except SessionDead:
            await mark_dead(phone)
            return
        save_data()
        if ok:
            await send(OWNER_ID, "✅ Kill ho gaya.", [[btn("Panel", f"r:{phone}")]])
        else:
            log.info("kill pending (fresh session) %s", phone)


def start_monitor(phone):
    old = tasks.get(phone)
    if old and not old.done():
        return
    tasks[phone] = asyncio.create_task(monitor(phone))


# ───────────────────────── LOGIN ──────────────────────────
async def login(chat, raw):
    sess = clean(raw)
    if len(sess) < 50:
        return await send(chat, "❌ Ye session string jaisa nahi lag raha.")

    c = TelegramClient(StringSession(sess), API_ID, API_HASH,
                       device_model="X-Bot", system_version="3.0")
    try:
        await c.connect()
        if not await c.is_user_authorized():
            await c.disconnect()
            return await send(chat, "❌ Session valid nahi / expire ho chuka.")
        me = await c.get_me()
    except Exception as e:
        try:
            await c.disconnect()
        except Exception:
            pass
        return await send(chat, f"❌ Connect fail: <code>{html.escape(str(e))}</code>")

    phone = me.phone or str(me.id)
    await drop_client(phone)
    clients[phone] = c

    accounts[phone] = {
        "session": sess, "auto": True, "whitelist": [],
        "name": f"{me.first_name or ''} {me.last_name or ''}".strip(),
        "uid": me.id,
    }
    save_data()

    try:
        auths = await fetch_auths(phone)
        before = len([a for a in auths if not a.current])
    except Exception:
        before = "?"

    await send(chat,
               f"✅ Login ho gaya: <b>{html.escape(accounts[phone]['name'])}</b>\n"
               f"<code>{html.escape(phone)}</code> | uid <code>{me.id}</code>\n"
               f"Active logins: <b>{before}</b>\n\n"
               f"Terminate try kar raha hoon...")

    await asyncio.sleep(START_DELAY)
    try:
        ok = await nuke(phone, "takeover")
    except SessionDead:
        return await mark_dead(phone)

    if ok:
        await send(chat, "✅ Sab clean.")
    else:
        await send(chat, "⚠️ Kuch reh gaye. Agar session 24h se nayi hai to Telegram "
                         "kill allow nahi karega — auto retry chalega, 24h baad sab katega.")
    start_monitor(phone)
    await show_panel(chat, phone)


HELP = (
    "<b>Session Manager</b>\n\n"
    "Session string bhejo — bot us account me login karke sabhi logins kaat dega.\n"
    "Uske baad har naya login auto-kill hoga.\n\n"
    "/list – sab accounts\n"
    "/killall – sab accounts ke sab logins kill\n"
    "/autoall on|off – sab par auto on/off\n"
    "/remove &lt;phone&gt; – account hatao\n"
    "/help – ye\n\n"
    "Panel me har login ke aage ❌ button hai, apna device rakhna ho to ✅ Keep dabao."
)


async def on_message(msg):
    chat = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    uid = msg["from"]["id"]

    if uid != OWNER_ID:
        return await send(chat, f"⛔ Not owner. Tumhara id: <code>{uid}</code>")

    if not text:
        return

    cmd = text.split()[0].lower()

    if cmd in ("/start", "/help"):
        return await send(chat, HELP)

    if cmd == "/list":
        if not accounts:
            return await send(chat, "Koi account nahi. Session string bhejo.")
        rows = [[btn(f"👤 {st.get('name') or '?'} — {p}", f"r:{p}")]
                for p, st in accounts.items()]
        rows.append([btn("🔪 KILL ALL ACCOUNTS", "kall")])
        return await send(chat, f"<b>{len(accounts)}</b> account(s):", rows)

    if cmd == "/killall":
        await send(chat, "🔪 Sab kill kar raha hoon...")
        for p in list(accounts):
            try:
                await nuke(p, "killall")
            except SessionDead:
                await mark_dead(p)
            except Exception as e:
                await send(chat, f"❌ {p}: {html.escape(str(e))}")
        return await send(chat, "✅ Done.")

    if cmd == "/autoall":
        val = len(text.split()) > 1 and text.split()[1].lower() == "on"
        for p, st in accounts.items():
            st["auto"] = val
            if val:
                start_monitor(p)
        save_data()
        return await send(chat, f"Auto: {'ON' if val else 'OFF'} (sab accounts)")

    if cmd == "/remove":
        parts = text.split()
        if len(parts) < 2:
            return await send(chat, "Usage: /remove 919999999999")
        await do_remove(chat, parts[1])
        return

    if text.startswith("/"):
        return await send(chat, "❓ /help")

    await login(chat, text)


async def do_remove(chat, phone):
    phone = phone.strip()
    if phone not in accounts:
        return await send(chat, "❌ Account nahi mila.")
    t = tasks.pop(phone, None)
    if t:
        t.cancel()
    await drop_client(phone)
    accounts.pop(phone, None)
    save_data()
    await send(chat, f"🗑 Removed <code>{html.escape(phone)}</code>")


async def on_cb(cb):
    uid = cb["from"]["id"]
    chat = cb["message"]["chat"]["id"]
    msg_id = cb["message"]["message_id"]
    data = cb.get("data", "")

    if uid != OWNER_ID:
        return await api("answerCallbackQuery", callback_query_id=cb["id"],
                         text="Not owner", show_alert=True)

    await api("answerCallbackQuery", callback_query_id=cb["id"])

    if data == "kall":
        await edit(chat, msg_id, "🔪 Sab accounts kill kar raha hoon...")
        for p in list(accounts):
            try:
                await nuke(p, "kall")
            except SessionDead:
                await mark_dead(p)
            except Exception:
                pass
        return await edit(chat, "✅ Sab clean.")

    parts = data.split(":")
    action, phone = parts[0], parts[1]
    if phone not in accounts:
        return await edit(chat, msg_id, "❌ Account hata diya gaya.")

    if action == "r":
        return await show_panel(chat, phone, msg_id)

    if action == "rm":
        return await do_remove(chat, phone)

    if action == "ka":
        await edit(chat, msg_id, "🔪 Kill kar raha hoon...")
        try:
            ok = await nuke(phone, "button")
        except SessionDead:
            return await mark_dead(phone)
        accounts[phone]["whitelist"] = []
        save_data()
        if not ok:
            await send(chat, "⚠️ Kill pending (session 24h se nayi ho sakti hai).")
        return await show_panel(chat, phone, msg_id)

    if action == "kp":
        try:
            auths = await fetch_auths(phone)
        except SessionDead:
            return await mark_dead(phone)
        st = accounts[phone]
        for a in auths:
            if not a.current and a.hash not in st["whitelist"]:
                st["whitelist"].append(a.hash)
        save_data()
        return await show_panel(chat, phone, msg_id)

    if action == "k":
        h = int(parts[2])
        st = accounts[phone]
        st["whitelist"] = [x for x in st["whitelist"] if x != h]
        save_data()
        try:
            c = await get_client(phone)
            await c(ResetAuthorizationRequest(hash=h))
        except FreshResetAuthorisationForbiddenError:
            await send(chat, "⚠️ Session 24h se nayi hai — Telegram abhi kill allow "
                             "nahi kar raha. 24h pura hote hi kat jayega.")
        except AuthKeyUnregisteredError:
            return await mark_dead(phone)
        except FloodWaitError as e:
            await asyncio.sleep(e.seconds + 2)
        except Exception as e:
            await send(chat, f"❌ {html.escape(str(e))}")
        return await show_panel(chat, phone, msg_id)

    if action in ("ao", "an"):
        st = accounts[phone]
        st["auto"] = action == "an"
        save_data()
        if st["auto"]:
            start_monitor(phone)
        return await show_panel(chat, phone, msg_id)


# ───────────────────────── MAIN ───────────────────────────
async def poll():
    offset = 0
    while True:
        r = await api("getUpdates", offset=offset, timeout=30,
                      allowed_updates=["message", "callback_query"])
        if not r.get("ok"):
            await asyncio.sleep(3)
            continue
        for u in r["result"]:
            offset = u["update_id"] + 1
            try:
                if "message" in u:
                    await on_message(u["message"])
                elif "callback_query" in u:
                    await on_cb(u["callback_query"])
            except Exception:
                log.exception("handler crash")


async def main():
    global HTTP
    if not all([BOT_TOKEN, OWNER_ID, API_ID, API_HASH]):
        raise SystemExit("BOT_TOKEN, OWNER_ID, API_ID, API_HASH sab set karo.")

    HTTP = aiohttp.ClientSession()

    if hasattr(store, "init"):
        await store.init()
        log.info("Postgres storage active")
    else:
        log.warning("DATABASE_URL nahi hai — local file storage (Heroku pe ephemeral)")

    await load_data()

    me = await api("getMe")
    if not me.get("ok"):
        raise SystemExit("Bot token galat hai.")
    log.info("Bot @%s online", me["result"]["username"])

    asyncio.create_task(saver())

    for phone, st in accounts.items():
        if st.get("auto"):
            start_monitor(phone)

    await send(OWNER_ID, f"🤖 Bot online. Accounts: {len(accounts)}\n/help")

    try:
        await poll()
    finally:
        for t in tasks.values():
            t.cancel()
        for p in list(clients):
            await drop_client(p)
        try:
            await store.save(accounts)
        except Exception:
            pass
        await HTTP.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
