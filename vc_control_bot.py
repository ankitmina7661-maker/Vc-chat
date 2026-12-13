import asyncio
import logging
import os
import shutil
import time

from io import BytesIO

import aiohttp
from pyrogram import Client, filters, idle, raw
from pyrogram.enums import ChatType
from pyrogram.errors import AuthKeyDuplicated, RPCError, Unauthorized
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pyrogram.raw.core import TLObject
from pyrogram.raw.core.primitives import Int, Long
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
# SEND_TARGET: "vc" (VC ke Message box me, default) | "group" (group chat) | "both"
SEND_TARGET = os.environ.get("SEND_TARGET", "vc").lower()
# Redeploy ke time purana container band hone ka wait (sec). Isse SESSION invalid hona rukta hai.
STARTUP_DELAY = int(os.environ.get("STARTUP_DELAY", "25"))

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
play_token = {"n": 0}    # DM audio play ka counter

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


# ---------------- VC MESSAGE BOX (in-call message) ----------------
class _SendGroupCallMessage(TLObject):
    """phone.sendGroupCallMessage (layer 217+). Purani Pyrogram me ye nahi hota,
    isliye khud define kiya hai."""

    __slots__ = ["call", "random_id", "message"]
    ID = 0xB1D11410
    QUALNAME = "functions.phone.SendGroupCallMessage"

    def __init__(self, *, call, random_id, message):
        self.call = call
        self.random_id = random_id
        self.message = message

    def write(self, *args):
        b = BytesIO()
        b.write(Int(self.ID, False))
        b.write(Int(0))  # flags
        b.write(self.call.write())
        b.write(Long(self.random_id))
        b.write(self.message.write())
        return b.getvalue()


async def get_input_call(chat_id):
    """Group ki chalu VC ka InputGroupCall nikalta hai."""
    peer = await user.resolve_peer(chat_id)
    if isinstance(peer, raw.types.InputPeerChannel):
        full = await user.invoke(raw.functions.channels.GetFullChannel(channel=peer))
        chat_full = full.full_chat
    else:
        full = await user.invoke(raw.functions.messages.GetFullChat(chat_id=peer.chat_id))
        chat_full = full.full_chat
    return getattr(chat_full, "call", None)


async def send_vc_message(chat_id, text):
    """VC ke Message box me message bhejta hai. Fail hone par Exception raise karta hai."""
    input_call = await get_input_call(chat_id)
    if input_call is None:
        raise RuntimeError("Is group me abhi koi VC chalu nahi hai.")

    random_id = int.from_bytes(os.urandom(8), "little", signed=True)
    msg = raw.types.TextWithEntities(text=text, entities=[])

    native = getattr(raw.functions.phone, "SendGroupCallMessage", None)
    if native is not None:
        # Agar library me ye function pehle se hai (naya Kurigram etc.)
        await user.invoke(native(call=input_call, random_id=random_id, message=msg))
        return

    req = _SendGroupCallMessage(call=input_call, random_id=random_id, message=msg)
    try:
        await user.session.send(req, wait_response=True, timeout=10)
    except (TimeoutError, asyncio.TimeoutError):
        # Server ka jawab naye format me hota hai jo purani library padh nahi pati.
        # Message aam taur par chala jata hai, isliye isse error nahi maante.
        log.info("VC message sent (reply parse nahi hua).")


async def deliver(chat_id, text, reply_to_message=None):
    """SEND_TARGET ke hisaab se VC box aur/ya group chat me bhejta hai.
    Return: error text (ya None agar sab theek)."""
    errors = []
    if SEND_TARGET in ("vc", "both"):
        try:
            await send_vc_message(chat_id, text)
        except Exception as e:
            log.warning("VC message error: %s", e)
            errors.append(f"VC: {e}")
    if SEND_TARGET in ("group", "both"):
        try:
            if reply_to_message is not None:
                await reply_to_message.reply_text(text)
            else:
                await user.send_message(chat_id, text)
        except Exception as e:
            log.warning("Group message error: %s", e)
            errors.append(f"Group: {e}")
    return "\n".join(errors) if errors else None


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


async def audio_duration(path):
    """ffprobe se audio ki length (seconds) nikalta hai."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        return float(out.decode().strip())
    except Exception:
        return 60.0


async def back_to_silence(chat_id, delay, token):
    """Audio khatam hone ke baad VC me wapas silent stream chala deta hai."""
    await asyncio.sleep(delay)
    if play_token["n"] != token:
        return  # beech me nayi audio aa gayi
    try:
        await call.play(chat_id, MediaStream(SILENCE, video_flags=MediaStream.Flags.IGNORE))
    except Exception as e:
        log.warning("silence restore error: %s", e)


async def audio_to_vc(_, message):
    # document ho to sirf audio type hi lo
    if message.document and not (message.document.mime_type or "").startswith("audio"):
        return
    cid = selected["chat_id"]
    if not cid:
        await message.reply_text("Pehle /start se group select karke VC join karao.")
        return

    status = await message.reply_text("⏳ Audio download ho rahi hai...")
    os.makedirs("downloads", exist_ok=True)
    path = None
    try:
        path = await message.download(file_name=f"downloads/{message.id}_{int(time.time())}")
        if not path:
            raise RuntimeError("download nahi hua")

        duration = await audio_duration(path)
        play_token["n"] += 1
        token = play_token["n"]

        await call.play(cid, MediaStream(path, video_flags=MediaStream.Flags.IGNORE))
        await status.edit_text(f"🔊 VC me play ho rahi hai ({int(duration)} sec): {selected['title']}")
        asyncio.create_task(back_to_silence(cid, duration + 1.5, token))
    except Exception as e:
        log.exception("audio play error")
        await status.edit_text(
            f"❌ Play nahi hua: {e}\n(Check: VC chalu hai aur /start se join kiya hai?)"
        )


async def manual_text(_, message):
    if not manual_mode["on"] or not selected["chat_id"]:
        return
    err = await deliver(selected["chat_id"], message.text)
    if err:
        await message.reply_text(f"❌ Nahi gaya:\n{err}")
    else:
        await message.reply_text("✅ Bhej diya.")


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
        await deliver(cid, answer, reply_to_message=message)


# ---------------- MAIN ----------------
async def main():
    global bot, user, call, me
    await make_silence()
    # Purana deployment band hone do, tabhi nayi session connect hogi
    log.info("%s sec wait (purana deployment band hone ke liye)...", STARTUP_DELAY)
    await asyncio.sleep(STARTUP_DELAY)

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
    bot.add_handler(MessageHandler(
        audio_to_vc, private_owner & (filters.voice | filters.audio | filters.document)
    ))
    bot.add_handler(CallbackQueryHandler(callbacks, owner_filter))
    user.add_handler(MessageHandler(group_ai, filters.group & filters.text))

    await bot.start()

    try:
        await user.start()
        await call.start()
    except (AuthKeyDuplicated, Unauthorized) as e:
        # SESSION_STRING kharab ho chuki hai. Crash karke baar-baar restart nahi karte,
        # warna Railway loop me connect karta rahega aur session aur kharab hoga.
        msg = (
            f"❌ SESSION_STRING invalid ho gayi: {e}\n\n"
            "Karo:\n"
            "1) Railway me sirf EK service/deployment chalao, baaki band karo\n"
            "2) Ye string kisi aur bot/host par mat chalao\n"
            "3) Nayi SESSION_STRING banao aur Variables me daalo\n"
            "4) Deploy karo"
        )
        log.error(msg)
        try:
            await bot.send_message(OWNER_ID, msg)
        except Exception:
            pass
        await idle()
        await bot.stop()
        return

    me = await user.get_me()
    log.info("Bot chalu ho gaya. Userbot: %s", me.first_name)
    try:
        await bot.send_message(OWNER_ID, "✅ Bot chalu ho gaya. /start bhejo.")
    except Exception:
        pass
    await idle()
    await bot.stop()
    await user.stop()


if __name__ == "__main__":
    asyncio.run(main())
