import asyncio
import logging
import os
import shutil
import time

import aiohttp
from pyrogram import Client, filters, idle
from pyrogram.enums import ChatType
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pytgcalls import PyTgCalls
from pytgcalls.types import MediaStream

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("vcbot")

# ---------------- ENV VARIABLES ----------------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]            # DM control wala bot
SESSION_STRING = os.environ["SESSION_STRING"]  # tumhara userbot account
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
OWNER_ID = int(os.environ["OWNER_ID"])         # sirf tum control kar sakoge
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
# AI_ALL=1 -> group ke har message par reply, warna sirf reply/mention par
AI_ALL = os.environ.get("AI_ALL", "0") == "1"

SILENCE = "silence.mp3"
PAGE_SIZE = 10

# ---------------- STATE ----------------
bot = None
user = None
call = None
me = None

groups = []              # [(chat_id, title)]
selected = {"chat_id": None, "title": None}
ai_chats = set()         # jin groups me AI reply ON hai
manual_mode = {"on": False}
last_ai_reply = {}       # flood se bachne ke liye cooldown

owner_filter = filters.user(OWNER_ID)


# ---------------- HELPERS ----------------
async def make_silence():
    """VC join karne ke liye ek silent audio file banata hai."""
    if os.path.exists(SILENCE):
        return
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg install nahi hai. Pehle ffmpeg install karo.")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
        "-t", "7200", "-c:a", "libmp3lame", "-b:a", "16k", SILENCE,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    if not os.path.exists(SILENCE):
        raise RuntimeError("silence.mp3 nahi ban payi (ffmpeg error).")


async def load_groups():
    groups.clear()
    async for d in user.get_dialogs():
        c = d.chat
        if c.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            groups.append((c.id, c.title or str(c.id)))


def groups_keyboard(page):
    total_pages = max(1, (len(groups) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = groups[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    rows = [
        [InlineKeyboardButton(title[:40], callback_data=f"sel:{cid}")]
        for cid, title in chunk
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Back", callback_data=f"pg:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"pg:{page + 1}"))
    rows.append(nav)
    return InlineKeyboardMarkup(rows)


async def ask_gemini(text):
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    payload = {
        "systemInstruction": {
            "parts": [{
                "text": "You are a friendly person chatting in a Telegram group. "
                        "Reply in the same language as the message, short (1-3 sentences)."
            }]
        },
        "contents": [{"role": "user", "parts": [{"text": text}]}],
    }
    try:
        timeout = aiohttp.ClientTimeout(total=40)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(url, json=payload) as r:
                data = await r.json()
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:
        log.warning("Gemini error: %s", e)
        return None


# ---------------- BOT (DM) HANDLERS ----------------
async def start_cmd(_, message):
    await load_groups()
    if not groups:
        await message.reply_text("Koi group nahi mila.")
        return
    await message.reply_text(
        "👇 Group select karo (jis ke VC me join karna hai):",
        reply_markup=groups_keyboard(0),
    )


async def callbacks(_, cq):
    data = cq.data or ""
    if data == "noop":
        await cq.answer()
        return

    if data.startswith("pg:"):
        await cq.message.edit_reply_markup(groups_keyboard(int(data[3:])))
        await cq.answer()
        return

    if data.startswith("sel:"):
        chat_id = int(data[4:])
        title = next((t for c, t in groups if c == chat_id), str(chat_id))
        selected["chat_id"] = chat_id
        selected["title"] = title
        await cq.answer("Join ho raha hai...")
        await cq.message.edit_text(f"⏳ {title} ke VC me join ho raha hai...")
        try:
            await call.play(chat_id, MediaStream(SILENCE))
            await cq.message.edit_text(
                f"✅ VC join ho gaya: {title}\n\n"
                "/airp - AI reply ON/OFF\n"
                "/mrep - manual reply ON/OFF\n"
                "/leave - VC se bahar"
            )
        except Exception as e:
            log.exception("join error")
            await cq.message.edit_text(
                f"❌ VC join nahi hua: {title}\n"
                "Check karo: group me VC chalu hai? account group me hai?\n\n"
                f"Error: {e}"
            )


async def airp_cmd(_, message):
    cid = selected["chat_id"]
    if not cid:
        await message.reply_text("Pehle /start se group select karo.")
        return
    if cid in ai_chats:
        ai_chats.discard(cid)
        await message.reply_text(f"🔴 AI reply OFF: {selected['title']}")
    else:
        ai_chats.add(cid)
        mode = "har message" if AI_ALL else "reply/mention"
        await message.reply_text(f"🟢 AI reply ON: {selected['title']} ({mode} par)")


async def mrep_cmd(_, message):
    if not selected["chat_id"]:
        await message.reply_text("Pehle /start se group select karo.")
        return
    manual_mode["on"] = not manual_mode["on"]
    if manual_mode["on"]:
        await message.reply_text(
            f"🟢 Manual mode ON: {selected['title']}\n"
            "Ab jo bhi yaha likhoge wo group chat me chala jayega.\n"
            "Band karne ke liye /mrep dubara bhejo."
        )
    else:
        await message.reply_text("🔴 Manual mode OFF")


async def leave_cmd(_, message):
    cid = selected["chat_id"]
    if not cid:
        await message.reply_text("Koi group select nahi hai.")
        return
    try:
        await call.leave_call(cid)
        await message.reply_text("👋 VC se bahar aa gaya.")
    except Exception as e:
        await message.reply_text(f"❌ Error: {e}")


async def manual_text(_, message):
    if not manual_mode["on"] or not selected["chat_id"]:
        return
    try:
        await user.send_message(selected["chat_id"], message.text)
        await message.reply_text("✅ Bhej diya.")
    except Exception as e:
        await message.reply_text(f"❌ Nahi gaya: {e}")


# ---------------- USERBOT (GROUP) HANDLER ----------------
async def group_ai(_, message):
    cid = message.chat.id
    if cid not in ai_chats or not message.text:
        return
    if message.from_user and message.from_user.id == me.id:
        return
    if message.from_user and message.from_user.is_bot:
        return

    replied_to_me = bool(
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == me.id
    )
    if not (AI_ALL or replied_to_me or message.mentioned):
        return

    now = time.time()
    if now - last_ai_reply.get(cid, 0) < 3:   # 3 sec cooldown
        return
    last_ai_reply[cid] = now

    answer = await ask_gemini(message.text)
    if answer:
        try:
            await message.reply_text(answer)
        except Exception as e:
            log.warning("send error: %s", e)


# ---------------- MAIN ----------------
async def main():
    global bot, user, call, me
    await make_silence()

    bot = Client("control_bot", api_id=API_ID, api_hash=API_HASH,
                 bot_token=BOT_TOKEN, in_memory=True)
    user = Client("userbot", api_id=API_ID, api_hash=API_HASH,
                  session_string=SESSION_STRING, in_memory=True)
    call = PyTgCalls(user)

    private_owner = filters.private & owner_filter
    bot.add_handler(MessageHandler(start_cmd, filters.command("start") & private_owner))
    bot.add_handler(MessageHandler(airp_cmd, filters.command("airp") & private_owner))
    bot.add_handler(MessageHandler(mrep_cmd, filters.command("mrep") & private_owner))
    bot.add_handler(MessageHandler(leave_cmd, filters.command("leave") & private_owner))
    bot.add_handler(MessageHandler(
        manual_text, private_owner & filters.text & ~filters.command(["start", "airp", "mrep", "leave"])
    ))
    bot.add_handler(CallbackQueryHandler(callbacks, owner_filter))
    user.add_handler(MessageHandler(group_ai, filters.group & filters.text))

    await bot.start()
    await user.start()
    await call.start()
    me = await user.get_me()
    log.info("Bot chalu ho gaya. Userbot: %s", me.first_name)
    await idle()
    await bot.stop()
    await user.stop()


if __name__ == "__main__":
    asyncio.run(main())
