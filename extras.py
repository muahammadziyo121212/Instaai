"""Qo'shimcha funksiyalar — instaai.py ga ulanadi (extras.setup).

Ichida: kunlik/haftalik avto-hisobot, spam izohni yashirish, Story / rasm / karusel joylash,
konkurs (g'olib tanlash), eng yaxshi joylash vaqti, AI kontent g'oyalari.

Bu fayl xato bersa ham asosiy bot ishlashda davom etadi.
Muhit o'zgaruvchilari (ixtiyoriy): DAILY_REPORT (default ha), WEEKLY_REPORT (default ha),
HIDE_SPAM (default yo'q), REPORT_HOUR (default 9, TZ_NAME vaqti bilan).
"""
import asyncio
import logging
import random
from collections import defaultdict
from datetime import datetime

import aiohttp
from aiogram import F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, KeyboardButton, Message

log = logging.getLogger("extras")
C = None  # instaai.py moduli (setup() ichida o'rnatiladi)
router = Router(name="extras")
_lock = asyncio.Lock()
_tasks = []

BTN_STORY = "📸 Story / Rasm"
BTN_GIVE = "🎁 Konkurs"
BTN_TIME = "🕒 Eng yaxshi vaqt"
BTN_IDEAS = "💡 G'oyalar"
BTN_MORE = "🧩 Qo'shimcha"
NEW_BUTTONS = [BTN_STORY, BTN_GIVE, BTN_TIME, BTN_IDEAS, BTN_MORE]

KINDS = ("story", "photo", "carousel")
NAMES = {"story": "📖 Story", "photo": "🖼 Rasm post", "carousel": "🎠 Karusel"}
DAYS = ["Dushanba", "Seshanba", "Chorshanba", "Payshanba", "Juma", "Shanba", "Yakshanba"]


class X:
    daily = True
    weekly = True
    hide = False
    hide_err = False
    hour = 9
    last_daily = None
    last_weekly = None


class Media(StatesGroup):
    wait = State()
    caption = State()


class Idea(StatesGroup):
    topic = State()


class TextInput(BaseFilter):
    """Oddiy matn: buyruq ham, menyu tugmasi ham emas."""

    async def __call__(self, message: Message) -> bool:
        t = message.text or ""
        return bool(t) and not t.startswith("/") and t not in C.MENU_TEXTS


# ======================================================================
# Spam izohni yashirish (instaai.py dagi stop-so'z tekshiruvidan chaqiriladi)
# ======================================================================
async def on_spam(c: dict) -> bool:
    if not X.hide:
        return False
    try:
        await C.ig._req("POST", c["id"], data={"hide": "true"}, retries=1)
        return True
    except Exception as e:
        log.warning("Izohni yashirib bo'lmadi: %s", e)
        if not X.hide_err:
            X.hide_err = True
            await C.notify_admins("⚠️ Izohni yashirib bo'lmadi:\n<code>" + C.esc(C.friendly_err(e))[:500] + "</code>\n"
                                  "Tokenda izohlarni boshqarish ruxsati kerak (instagram_manage_comments).")
        return False


# ======================================================================
# Avto-hisobotlar
# ======================================================================
async def send_daily():
    midnight = int(datetime.now(C.TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    cur = (midnight - 86400, midnight)
    prev = (midnight - 2 * 86400, midnight - 86400)
    text, _ = await C.build_stats("📊 Kunlik hisobot (kecha)", cur, prev, "undan oldingi kun")
    await C.notify_admins(text)


async def send_weekly():
    text, plain = await C.build_stats("📈 Haftalik hisobot (7 kun)", *C.week_ranges(), "oldingi 7 kun")
    try:
        reels = await C.top_reels()
        lines = [f"{i}. [{C.reel_local_time(x)}] {(x.get('caption') or '')[:80]!r} | {x['ins']}" for i, x in enumerate(reels, 1)]
        data = plain + "\n\nOxirgi videolar (joylangan vaqti, caption, ko'rsatkichlar):\n" + "\n".join(lines)
        answer = await C.ai.analyze(C.st, data)
        text += "\n\n🧠 <b>AI tahlil</b>\n" + C.esc(answer[:2000])
    except Exception as e:
        log.warning("Haftalik AI tahlil olinmadi: %s", e)
    await C.notify_admins(text[:4000])


async def reports_loop():
    await asyncio.sleep(30)
    while True:
        try:
            now = datetime.now(C.TZ)
            if now.hour >= X.hour:
                today = now.date()
                if X.daily and X.last_daily != today:
                    X.last_daily = today
                    await send_daily()
                if X.weekly and now.weekday() == 0 and X.last_weekly != today:
                    X.last_weekly = today
                    await send_weekly()
        except Exception as e:
            log.warning("Avto-hisobot xatosi: %s", e)
        await asyncio.sleep(300)


def _onoff(v: bool) -> str:
    return "✅ yoqilgan" if v else "⛔ o'chiq"


def panel():
    text = ("🧩 <b>Qo'shimcha sozlamalar</b>\n\n"
            f"📊 Kunlik hisobot (har kuni {X.hour:02d}:00): <b>{_onoff(X.daily)}</b>\n"
            f"📈 Haftalik hisobot + AI tahlil (dushanba): <b>{_onoff(X.weekly)}</b>\n"
            f"🙈 Spam izohni yashirish (stop-so'z bo'lsa): <b>{_onoff(X.hide)}</b>\n\n"
            "<i>Sozlamalar xotirada turadi: bot qayta ishga tushsa, Render muhit o'zgaruvchilariga qaytadi "
            "(DAILY_REPORT, WEEKLY_REPORT, HIDE_SPAM, REPORT_HOUR).</i>")
    kb = C.ikb([
        [("📊 Kunlik hisobot: yoq/o'chir", "xs:daily")],
        [("📈 Haftalik hisobot: yoq/o'chir", "xs:weekly")],
        [("🙈 Spam yashirish: yoq/o'chir", "xs:hide")],
        [("📨 Kunlik hozir", "xs:nowday"), ("📨 Haftalik hozir", "xs:nowweek")],
    ])
    return text, kb


@router.message(Command("more"))
@router.message(F.text == BTN_MORE)
async def btn_more(m: Message, state: FSMContext):
    await state.clear()
    text, kb = panel()
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("xs:"))
async def cb_panel(cq: CallbackQuery):
    action = cq.data.split(":")[1]
    if action in ("nowday", "nowweek"):
        await cq.answer("Tayyorlanmoqda…")
        try:
            await (send_daily() if action == "nowday" else send_weekly())
        except Exception as e:
            await cq.message.answer(f"❌ <code>{C.esc(C.friendly_err(e))}</code>")
        return
    if action == "daily":
        X.daily = not X.daily
    elif action == "weekly":
        X.weekly = not X.weekly
    elif action == "hide":
        X.hide = not X.hide
        X.hide_err = False
    text, kb = panel()
    await C.safe_edit(cq.message, text, reply_markup=kb)
    await cq.answer("Saqlandi")


# ======================================================================
# Story / rasm / karusel joylash
# ======================================================================
async def _catbox(data: bytes, filename: str, ctype: str) -> str:
    uh = C.cfg.catbox_userhash
    first = {"reqtype": "fileupload"}
    if uh:
        first["userhash"] = uh
    targets = [(C.CATBOX_API, first), (C.LITTERBOX_API, {"reqtype": "fileupload", "time": "72h"})]
    errors = []
    for api, extra in targets:
        for _ in range(2):
            try:
                form = aiohttp.FormData()
                for k, v in extra.items():
                    form.add_field(k, v)
                form.add_field("fileToUpload", data, filename=filename, content_type=ctype)
                async with C.http.post(api, data=form, timeout=aiohttp.ClientTimeout(total=600)) as r:
                    text = (await r.text()).strip()
                    code = r.status
                if code == 200 and text.startswith("https://"):
                    return text
                errors.append(text[:120] or f"HTTP {code}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                errors.append(str(e)[:120])
            await asyncio.sleep(3)
    raise C.IGError("Fayl yuklanmadi — " + " | ".join(errors)[:300])


async def _host(item: dict, status, label: str = "") -> str:
    await C._set_status(status, f"⬇️ {label}Telegramdan olinmoqda…")
    if item["t"] == "photo":
        data = (await C.bot.download(item["id"])).read()
    else:
        data = await C.get_video_bytes({"type": "file", "file_id": item["id"]})
    await C._set_status(status, f"☁️ {label}yuklanmoqda… ({len(data) / 1048576:.1f} MB)")
    if item["t"] == "photo":
        return await _catbox(data, "photo.jpg", "image/jpeg")
    return await _catbox(data, "video.mp4", "video/mp4")


async def _ready(cid: str, video: bool):
    if video:
        await C.ig._wait_ready(cid)
        return
    try:
        await C.ig._wait_ready(cid, timeout=60)
    except C.IGError:
        await asyncio.sleep(3)


async def _publish(cid: str) -> str:
    for i in range(4):
        try:
            r = await C.ig._req("POST", f"{C.ig.account_id}/media_publish", data={"creation_id": cid}, retries=1)
            return r["id"]
        except C.IGError as e:
            if i == 3 or e.code not in (1, 2, 4, 9007):
                raise
            await asyncio.sleep(10)


async def _container(params: dict) -> str:
    return (await C.ig._req("POST", f"{C.ig.account_id}/media", data=params))["id"]


async def publish_story(item, status):
    url = await _host(item, status)
    await C._set_status(status, "📤 Instagramga yuborilmoqda…")
    params = {"media_type": "STORIES", ("image_url" if item["t"] == "photo" else "video_url"): url}
    cid = await _container(params)
    await _ready(cid, item["t"] == "video")
    return await _publish(cid)


async def publish_photo(item, caption, status):
    url = await _host(item, status)
    await C._set_status(status, "📤 Instagramga yuborilmoqda…")
    cid = await _container({"image_url": url, "caption": caption[:2200]})
    await _ready(cid, False)
    return await _publish(cid)


async def publish_carousel(items, caption, status):
    ids = []
    for i, it in enumerate(items, 1):
        url = await _host(it, status, f"({i}/{len(items)}) ")
        p = {"is_carousel_item": "true"}
        if it["t"] == "photo":
            p["image_url"] = url
        else:
            p["media_type"] = "VIDEO"
            p["video_url"] = url
        cid = await _container(p)
        await _ready(cid, it["t"] == "video")
        ids.append(cid)
    await C._set_status(status, "📤 Karusel Instagramga yuborilmoqda…")
    parent = await _container({"media_type": "CAROUSEL", "children": ",".join(ids), "caption": caption[:2200]})
    await _ready(parent, False)
    return await _publish(parent)


@router.message(Command("story"))
@router.message(F.text == BTN_STORY)
async def btn_story(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Nimani joylaymiz?", reply_markup=C.ikb([
        [("📖 Story", "xm:story"), ("🖼 Rasm post", "xm:photo")],
        [("🎠 Karusel", "xm:carousel"), ("❌ Bekor", "xm:cancel")]]))


async def show_confirm(m: Message, state: FSMContext):
    d = await state.get_data()
    kind = d.get("kind")
    body = NAMES[kind] + (f" · {len(d.get('items', []))} ta fayl" if kind == "carousel" else "")
    rows = [[("🚀 Hozir joylash", "xm:go")]]
    if kind != "story":
        body += f"\n\n📝 <b>Caption:</b>\n{C.esc(d.get('caption')) or '<i>(bo‘sh)</i>'}"
        rows.append([("✍️ Captionni o'zgartirish", "xm:cap")])
    rows.append([("❌ Bekor", "xm:cancel")])
    await m.answer(body, reply_markup=C.ikb(rows))


CAPTION_PROMPT = "✍️ Caption yozing.\n«-» — captionsiz\n«ai: mavzu» — AI yozadi"


@router.callback_query(F.data.startswith("xm:"))
async def cb_media(cq: CallbackQuery, state: FSMContext):
    action = cq.data.split(":")[1]
    if action == "cancel":
        await state.clear()
        await cq.answer("Bekor qilindi")
        try:
            await cq.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    if action in KINDS:
        await state.clear()
        await state.set_state(Media.wait)
        await state.update_data(kind=action, items=[], caption="")
        hints = {"story": "📖 Story uchun rasm yoki video yuboring (video 20 MB gacha).",
                 "photo": "🖼 Rasmni yuboring (rasm sifatida, fayl emas).",
                 "carousel": "🎠 2–10 ta rasm/video yuboring (albom qilib ham bo'ladi). Hammasi kelgach «✅ Tayyor» ni bosing."}
        await cq.answer()
        return await cq.message.answer(hints[action] + "\nBekor qilish: /cancel")
    d = await state.get_data()
    items = d.get("items") or []
    kind = d.get("kind")
    if kind not in KINDS or not items:
        return await cq.answer("Sessiya eskirgan. Qaytadan boshlang.", show_alert=True)
    await cq.answer()
    if action == "done":
        if len(items) < 2:
            return await cq.message.answer("🎠 Kamida 2 ta fayl kerak.")
        await state.set_state(Media.caption)
        await cq.message.answer(CAPTION_PROMPT)
    elif action == "cap":
        await state.set_state(Media.caption)
        await cq.message.answer(CAPTION_PROMPT)
    elif action == "go":
        await state.clear()
        try:
            await cq.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        status = await cq.message.answer("⏳ Tayyorlanmoqda…")
        caption = d.get("caption", "")
        try:
            if kind == "story":
                mid = await publish_story(items[0], status)
            elif kind == "photo":
                mid = await publish_photo(items[0], caption, status)
            else:
                mid = await publish_carousel(items, caption, status)
            link = await C.ig.permalink(mid)
            await status.edit_text(f"✅ <b>{NAMES[kind]} joylandi!</b>\n{C.esc(link)}")
        except Exception as e:
            log.error("Joylash xatosi: %s", e, exc_info=e)
            await C._set_status(status, f"❌ <b>Joylanmadi</b>\n<code>{C.esc(C.friendly_err(e))[:900]}</code>")


@router.message(Media.wait, F.photo | F.video | (F.document & F.document.mime_type.startswith("video/")))
async def got_media(m: Message, state: FSMContext):
    if m.photo:
        it = {"t": "photo", "id": m.photo[-1].file_id}
    else:
        it = {"t": "video", "id": (m.video or m.document).file_id}
    n = None
    async with _lock:
        d = await state.get_data()
        kind = d.get("kind")
        if kind == "photo":
            if it["t"] != "photo":
                return await m.answer("🖼 Bu rejimda faqat rasm kerak.")
            await state.update_data(items=[it])
            await state.set_state(Media.caption)
            return await m.answer(CAPTION_PROMPT)
        if kind == "story":
            await state.update_data(items=[it])
            await state.set_state(None)
        else:
            items = list(d.get("items", []))
            if len(items) >= 10:
                n = -1
            else:
                items.append(it)
                await state.update_data(items=items)
                n = len(items)
    if kind == "story":
        return await show_confirm(m, state)
    kb = C.ikb([[("✅ Tayyor", "xm:done"), ("❌ Bekor", "xm:cancel")]])
    if n == -1:
        return await m.answer("⚠️ 10 tadan ko'p bo'lmaydi. «✅ Tayyor» ni bosing.", reply_markup=kb)
    await asyncio.sleep(1.5)
    d = await state.get_data()
    if len(d.get("items", [])) == n:
        await m.answer(f"➕ {n} ta fayl qo'shildi (2–10 ta kerak).", reply_markup=kb)


@router.message(Media.wait, TextInput())
async def media_wait_text(m: Message):
    await m.answer("Rasm yoki video yuboring (bekor qilish: /cancel).")


@router.message(Media.caption, TextInput())
async def got_caption(m: Message, state: FSMContext):
    text = m.text.strip()
    if text.lower().startswith("ai:"):
        wait = await m.answer("🤖 Caption yozilmoqda…")
        try:
            cap = (await C.ai.caption(C.st, text[3:].strip() or "rasm"))[:2200]
        except Exception as e:
            return await wait.edit_text(f"❌ <code>{C.esc(C.friendly_err(e))}</code>\nQayta urinib ko'ring.")
        await wait.delete()
    elif text == "-":
        cap = ""
    else:
        cap = text[:2200]
    await state.update_data(caption=cap)
    await state.set_state(None)
    await show_confirm(m, state)


# ======================================================================
# Konkurs
# ======================================================================
async def all_comments(media_id: str, cap: int = 2500) -> list:
    out, after = [], None
    for _ in range(25):
        params = {"fields": "id,text,username,timestamp", "limit": 100}
        if after:
            params["after"] = after
        r = await C.ig._req("GET", f"{media_id}/comments", params=params)
        out += r.get("data", [])
        paging = r.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not after or not paging.get("next") or len(out) >= cap:
            break
    return out


@router.message(Command("giveaway"))
@router.message(F.text == BTN_GIVE)
async def btn_give(m: Message, state: FSMContext):
    await state.clear()
    wait = await m.answer("⏳ Postlar olinmoqda…")
    try:
        media = await C.ig.get_media(8)
    except Exception as e:
        return await wait.edit_text(f"❌ <code>{C.esc(C.friendly_err(e))}</code>")
    if not media:
        return await wait.edit_text("Postlar topilmadi.")
    rows = []
    for x in media:
        cap = (x.get("caption") or "(captionsiz)").replace("\n", " ")[:28]
        rows.append([(f"💬{x.get('comments_count', 0)} · {cap}", f"xg:p:{x['id']}")])
    rows.append([("❌ Bekor", "xg:x")])
    await wait.edit_text("🎁 <b>Konkurs</b>\nQaysi postdagi izohchilar orasidan g'olib tanlaymiz?", reply_markup=C.ikb(rows))


@router.callback_query(F.data.startswith("xg:"))
async def cb_give(cq: CallbackQuery):
    parts = cq.data.split(":")
    action = parts[1]
    if action == "x":
        await cq.answer()
        return await C.safe_edit(cq.message, "Bekor qilindi.")
    mid = parts[2]
    if action == "p":
        await cq.answer()
        rows = [[(f"{n} ta", f"xg:r:{mid}:{n}") for n in (1, 2, 3, 5)]]
        return await C.safe_edit(cq.message, "🎁 Nechta g'olib tanlaymiz?", reply_markup=C.ikb(rows))
    if action == "r":
        n = int(parts[3])
        await cq.answer("Izohlar yig'ilmoqda…")
        try:
            comments = await all_comments(mid)
            own = (C.st.own_username or "").lower()
            if not own:
                own = ((await C.ig.account_info()).get("username") or "").lower()
        except Exception as e:
            return await cq.message.answer(f"❌ <code>{C.esc(C.friendly_err(e))}</code>")
        users = {}
        for c in comments:
            u = (c.get("username") or "").lower()
            if u and u != own:
                users.setdefault(u, c)
        pool = list(users.values())
        if not pool:
            return await cq.message.answer("Bu postda ishtirokchi (boshqa akkauntlardan izoh) topilmadi.")
        winners = random.SystemRandom().sample(pool, min(n, len(pool)))
        lines = [f"🏆 @{C.esc(w.get('username'))} — «{C.esc((w.get('text') or '')[:80])}»" for w in winners]
        text = (f"🎁 <b>Konkurs natijasi</b>\n\nIzohlar: {len(comments)} · ishtirokchi: <b>{len(pool)}</b> (har kimdan bittadan)\n\n"
                + "\n".join(lines))
        await cq.message.answer(text, reply_markup=C.ikb([[("🔄 Qayta tanlash", f"xg:r:{mid}:{n}")]]))


# ======================================================================
# Eng yaxshi joylash vaqti (o'z videolaringiz natijalariga qarab)
# ======================================================================
@router.message(Command("besttime"))
@router.message(F.text == BTN_TIME)
async def btn_time(m: Message, state: FSMContext):
    await state.clear()
    wait = await m.answer("⏳ Videolar tahlil qilinmoqda…")
    try:
        reels = await C.top_reels(30)
    except Exception as e:
        return await wait.edit_text(f"❌ <code>{C.esc(C.friendly_err(e))}</code>")
    by_block, by_day, total = defaultdict(list), defaultdict(list), []
    for x in reels:
        ts = C.parse_ts(x.get("timestamp"))
        score = x["ins"].get("views") or x["ins"].get("reach") or 0
        if not ts:
            continue
        loc = ts.astimezone(C.TZ)
        by_block[loc.hour // 3].append(score)
        by_day[loc.weekday()].append(score)
        total.append(score)
    if len(total) < 5 or not sum(total):
        return await wait.edit_text("Tahlil uchun kamida 5 ta ko'rsatkichli video kerak. Ko'proq video joylangach qayta urinib ko'ring.")
    avg = lambda v: sum(v) / len(v)
    blocks = sorted(by_block.items(), key=lambda kv: avg(kv[1]), reverse=True)[:3]
    days = sorted(by_day.items(), key=lambda kv: avg(kv[1]), reverse=True)[:3]
    text = (f"🕒 <b>Eng yaxshi joylash vaqti</b>\n<i>Oxirgi {len(total)} ta video asosida, o'rtacha ko'rishlar "
            f"({C.esc(C.cfg.tz)} vaqti). Umumiy o'rtacha: ~{int(avg(total))}</i>\n\n⏰ <b>Soat bo'yicha:</b>\n")
    text += "\n".join(f"{i}. {b * 3:02d}:00–{b * 3 + 3:02d}:00 — ~{int(avg(v))} ({len(v)} ta video)" for i, (b, v) in enumerate(blocks, 1))
    text += "\n\n📅 <b>Kun bo'yicha:</b>\n"
    text += "\n".join(f"{i}. {DAYS[d]} — ~{int(avg(v))} ({len(v)} ta video)" for i, (d, v) in enumerate(days, 1))
    text += "\n\n<i>Eslatma: bu sizning videolaringiz natijasiga asoslangan; videolar kam bo'lsa, taxminiy.</i>"
    await wait.edit_text(text)


# ======================================================================
# AI kontent g'oyalari
# ======================================================================
@router.message(Command("ideas"))
@router.message(F.text == BTN_IDEAS)
async def btn_ideas(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Idea.topic)
    await m.answer("💡 Qaysi mavzu/yo'nalish uchun Reels g'oyalari kerak? (masalan: «fitnes», «kafe»)\n"
                   "«-» yuborsangiz — oxirgi postlaringizga qarab tavsiya beraman. Bekor qilish: /cancel")


@router.message(Idea.topic, TextInput())
async def ideas_run(m: Message, state: FSMContext):
    topic = m.text.strip()
    await state.clear()
    wait = await m.answer("🤖 G'oyalar o'ylanmoqda…")
    try:
        if topic == "-":
            caps = []
            try:
                media = await C.ig.get_media(10)
                caps = [(x.get("caption") or "")[:120].replace("\n", " ") for x in media if x.get("caption")]
            except Exception:
                pass
            topic = ("Akkauntning oxirgi postlari: " + " | ".join(caps[:8])) if caps else "umumiy mavzu"
        system = C.ai.system_prompt(C.st, (
            "Instagram Reels uchun 7 ta kontent g'oyasi yoz. Har biri raqamlangan va shu tuzilmada: "
            "🎬 sarlavha; 🪝 birinchi 3 soniyadagi hook; 📝 qisqa ssenariy (2-3 gap); #️⃣ 3-4 ta hashtag. "
            "G'oyalar bir-biridan farq qilsin va amaliy bo'lsin."))
        text = await C.ai._complete(system, [{"role": "user", "content": f"Mavzu: {topic}"}], temperature=1.0, max_tokens=3000)
    except Exception as e:
        return await wait.edit_text(f"❌ <code>{C.esc(C.friendly_err(e))}</code>")
    await wait.delete()
    for i in range(0, len(text), 3800):
        await m.answer(C.esc(text[i:i + 3800]))


# ======================================================================
# Ulash
# ======================================================================
def setup(core, dp):
    global C
    C = core
    X.daily = C._bool("DAILY_REPORT", True)
    X.weekly = C._bool("WEEKLY_REPORT", True)
    X.hide = C._bool("HIDE_SPAM", False)
    try:
        X.hour = min(23, max(0, int(C._env("REPORT_HOUR", "9"))))
    except ValueError:
        X.hour = 9
    now = datetime.now(C.TZ)
    if now.hour >= X.hour:  # qayta ishga tushganda bugungi hisobot takror yuborilmasin
        X.last_daily = now.date()
        X.last_weekly = now.date()
    router.message.filter(C.IsAdmin())
    router.callback_query.filter(C.IsAdmin())
    C.MENU_TEXTS.update(NEW_BUTTONS)
    try:
        rows = C.MAIN_MENU.keyboard
        rows.insert(max(0, len(rows) - 1), [KeyboardButton(text=BTN_STORY), KeyboardButton(text=BTN_GIVE)])
        rows.insert(max(0, len(rows) - 1), [KeyboardButton(text=BTN_TIME), KeyboardButton(text=BTN_IDEAS)])
        rows.insert(max(0, len(rows) - 1), [KeyboardButton(text=BTN_MORE)])
    except Exception as e:
        log.warning("Menyuga tugma qo'shilmadi (buyruqlar ishlaydi: /story /giveaway /besttime /ideas /more): %s", e)
    dp.include_router(router)
    _tasks.append(asyncio.create_task(reports_loop()))
    log.info("extras.py ulandi: kunlik=%s haftalik=%s spam-yashirish=%s soat=%s", X.daily, X.weekly, X.hide, X.hour)
