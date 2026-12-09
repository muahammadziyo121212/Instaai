"""Instagram boshqaruv boti (@isamu_ww) — BITTA FAYL. Render Web Service uchun.
aiogram v3, polling + /health. Baza yo'q: hamma sozlama muhit o'zgaruvchilarida (Render Environment).

MAJBURIY: TELEGRAM_BOT_TOKEN, ADMIN_TELEGRAM_IDS (vergul bilan), INSTAGRAM_ACCESS_TOKEN,
          INSTAGRAM_ACCOUNT_ID, AI_API_KEY
IXTIYORIY: AI_PROVIDER (gemini|openai), AI_MODEL, META_APP_ID, TZ_NAME, POLL_INTERVAL, AUTO_REPLY_DEFAULT,
           REPLY_LANGUAGE (uz|ru|en|auto), STOP_WORDS, PUBLIC_AI, COMMENT_MAX_AGE_HOURS, GRAPH_VERSION, IG_GRAPH_HOST
Render: Build `pip install -r requirements.txt`, Start `python main.py`, Health Check Path `/health`.
"""
import asyncio
import html
import logging
import os
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import BaseFilter, Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, LinkPreviewOptions, Message, ReplyKeyboardMarkup)



# ======================================================================
# SOZLAMALAR (muhit o'zgaruvchilari)
# ======================================================================
try:  # lokal ishlatishda .env faylini o'qiydi (Render'da shart emas)
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _bool(name: str, default: bool) -> bool:
    v = _env(name)
    return default if not v else v.lower() in ("1", "true", "yes", "on", "ha")


@dataclass(frozen=True)
class Config:
    telegram_token: str
    admin_ids: frozenset
    ig_token: str
    ig_account_id: str
    graph_host: str
    graph_version: str
    ai_provider: str
    ai_key: str
    ai_model: str
    poll_interval: int
    comment_max_age_h: int
    media_scan: int
    tz: str
    port: int
    public_ai: bool
    auto_reply_default: bool
    reply_language_default: str
    stop_words_default: tuple
    external_url: str
    meta_app_id: str


def load_config() -> Config:
    required = [
        "TELEGRAM_BOT_TOKEN",
        "ADMIN_TELEGRAM_IDS",
        "INSTAGRAM_ACCESS_TOKEN",
        "INSTAGRAM_ACCOUNT_ID",
        "AI_API_KEY",
    ]
    missing = [k for k in required if not _env(k)]
    if missing:
        raise RuntimeError("Muhit o'zgaruvchilari yetishmayapti: " + ", ".join(missing))

    token = _env("INSTAGRAM_ACCESS_TOKEN")
    # "IG..." bilan boshlanuvchi token = Instagram Login, "EAA..." = Facebook Login
    host = _env("IG_GRAPH_HOST") or (
        "https://graph.instagram.com" if token.startswith("IG") else "https://graph.facebook.com"
    )
    provider = _env("AI_PROVIDER", "gemini").lower()
    if provider not in ("gemini", "openai"):
        raise RuntimeError("AI_PROVIDER faqat 'gemini' yoki 'openai' bo'lishi mumkin")
    default_model = "gemini-2.5-flash" if provider == "gemini" else "gpt-4o-mini"

    return Config(
        telegram_token=_env("TELEGRAM_BOT_TOKEN"),
        admin_ids=frozenset(int(x) for x in re.split(r"[,\s]+", _env("ADMIN_TELEGRAM_IDS")) if x),
        ig_token=token,
        ig_account_id=_env("INSTAGRAM_ACCOUNT_ID"),
        graph_host=host.rstrip("/"),
        graph_version=_env("GRAPH_VERSION", "v21.0"),
        ai_provider=provider,
        ai_key=_env("AI_API_KEY"),
        ai_model=_env("AI_MODEL") or default_model,
        poll_interval=max(30, int(_env("POLL_INTERVAL", "120"))),
        comment_max_age_h=int(_env("COMMENT_MAX_AGE_HOURS", "24")),
        media_scan=int(_env("MEDIA_SCAN", "6")),
        tz=_env("TZ_NAME", "Asia/Tashkent"),
        port=int(_env("PORT", "10000")),
        public_ai=_bool("PUBLIC_AI", True),
        auto_reply_default=_bool("AUTO_REPLY_DEFAULT", False),
        reply_language_default=_env("REPLY_LANGUAGE", "uz"),
        stop_words_default=tuple(w.strip().lower() for w in _env("STOP_WORDS").split(",") if w.strip()),
        external_url=_env("RENDER_EXTERNAL_URL"),
        meta_app_id=_env("META_APP_ID"),
    )


# ======================================================================
# HOLAT VA AI USLUBLARI
# ======================================================================
# kalit: (menyudagi nom, system prompt qismi)
STYLES = {
    "friendly": ("🤝 Do'stona", "Samimiy, iliq va do'stona ohangda gapir. Ba'zan mos emoji ishlat."),
    "formal": ("🎩 Rasmiy", "Rasmiy, hurmatli va aniq ohangda gapir. Emoji ishlatma."),
    "short": ("⚡ Qisqa", "Juda qisqa va lo'nda javob ber: bitta-ikkita gap, ortiqcha so'zsiz."),
    "sales": ("💰 Sotuvga yo'naltirilgan", "Ishonchli, ishontiruvchi ohangda gapir, foydani ko'rsat va muloyim tarzda xaridga/DM yozishga undagin. Bosim o'tkazma."),
    "custom": ("✍️ Maxsus", ""),
}


class BotState:
    def __init__(self, cfg):
        self.style = "friendly"
        self.custom_prompt = ""
        self.auto_reply = cfg.auto_reply_default
        self.language = cfg.reply_language_default if cfg.reply_language_default in ("uz", "ru", "en", "auto") else "uz"
        self.stop_words = set(cfg.stop_words_default)
        self.history = {}  # user_id -> deque (qisqa suhbat konteksti)
        self.seen = OrderedDict()  # ko'rib chiqilgan izoh ID lari
        self.pending = OrderedDict()  # admin javobini kutayotgan izohlar
        self.recent_replies = deque(maxlen=8)  # takrorlanmaslik uchun oxirgi javoblar
        self.queue = []  # rejalashtirilgan videolar
        self.next_id = 1
        self.own_username = None

    def mark_seen(self, cid: str):
        self.seen[cid] = True
        while len(self.seen) > 3000:
            self.seen.popitem(last=False)

    def add_pending(self, comment: dict):
        self.pending[comment["id"]] = comment
        while len(self.pending) > 200:
            self.pending.popitem(last=False)


# ======================================================================
# INSTAGRAM GRAPH API KLIENTI
# ======================================================================
log = logging.getLogger("instagram")

ACCOUNT_METRICS = [
    "reach", "views", "profile_views", "accounts_engaged",
    "total_interactions", "likes", "comments", "shares", "saves",
]
REEL_METRICS = ["reach", "views", "likes", "comments", "shares", "saved", "total_interactions"]


class IGError(Exception):
    def __init__(self, message, code=None, status=None):
        super().__init__(message)
        self.code = code
        self.status = status


class InstagramClient:
    def __init__(self, cfg, session: aiohttp.ClientSession):
        self.cfg = cfg
        self.session = session
        self.account_id = cfg.ig_account_id
        self.token = cfg.ig_token
        self.version = cfg.graph_version
        self.base = f"{cfg.graph_host}/{cfg.graph_version}"

    # ---------------------------------------------------------------- asosiy so'rov
    async def _req(self, method: str, path: str, *, params=None, data=None, retries: int = 3) -> dict:
        url = f"{self.base}/{path.lstrip('/')}"
        payload = dict(params or data or {})
        payload["access_token"] = self.token
        last = None
        for attempt in range(retries):
            try:
                kw = {"params": payload} if method == "GET" else {"data": payload}
                async with self.session.request(method, url, **kw) as r:
                    body = await r.json(content_type=None)
                    if r.status < 400 and "error" not in body:
                        return body
                    err = (body or {}).get("error", {})
                    last = IGError(err.get("message", f"HTTP {r.status}"), err.get("code"), r.status)
                    # vaqtinchalik xatolar: qayta urinamiz; qolganini darhol qaytaramiz
                    retryable = r.status >= 500 or r.status == 429 or err.get("code") in (1, 2, 4, 17, 32, 613)
                    if not retryable:
                        raise last
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last = IGError(f"Tarmoq xatosi: {e}")
            if attempt < retries - 1:
                await asyncio.sleep(2 ** (attempt + 1))
        raise last

    # ---------------------------------------------------------------- akkaunt
    async def account_info(self) -> dict:
        return await self._req("GET", self.account_id, params={"fields": "username,followers_count,follows_count,media_count"})

    async def get_media(self, limit: int = 25) -> list:
        r = await self._req("GET", f"{self.account_id}/media", params={
            "fields": "id,caption,media_type,media_product_type,permalink,timestamp,like_count,comments_count",
            "limit": limit,
        })
        return r.get("data", [])

    async def permalink(self, media_id: str) -> str:
        try:
            r = await self._req("GET", media_id, params={"fields": "permalink"})
            return r.get("permalink", "")
        except IGError:
            return ""

    # ---------------------------------------------------------------- izohlar
    async def get_comments(self, media_id: str, limit: int = 30) -> list:
        r = await self._req("GET", f"{media_id}/comments", params={
            "fields": "id,text,username,timestamp,like_count,replies{username}",
            "limit": limit,
        })
        return r.get("data", [])

    async def recent_comments(self, media_limit: int = 6, per_media: int = 30) -> list:
        media = await self.get_media(media_limit)
        results = await asyncio.gather(*[self.get_comments(m["id"], per_media) for m in media], return_exceptions=True)
        out = []
        for m, comments in zip(media, results):
            if isinstance(comments, Exception):
                log.warning("Izohlarni olib bo'lmadi (%s): %s", m["id"], comments)
                continue
            for c in comments:
                c["media_id"] = m["id"]
                c["media_caption"] = (m.get("caption") or "")[:300]
                c["media_permalink"] = m.get("permalink", "")
                out.append(c)
        return out

    async def reply_comment(self, comment_id: str, message: str) -> dict:
        return await self._req("POST", f"{comment_id}/replies", data={"message": message[:2000]})

    # ---------------------------------------------------------------- Reels joylash
    async def publish_reel(self, *, caption: str = "", video_url: str = None, video_bytes: bytes = None) -> str:
        """Konteyner yaratish -> (fayl yuklash) -> holatni tekshirish -> publish. Media ID qaytaradi."""
        params = {"media_type": "REELS", "caption": caption, "share_to_feed": "true"}
        if video_url:
            params["video_url"] = video_url
        elif video_bytes:
            params["upload_type"] = "resumable"
        else:
            raise IGError("Video manbasi ko'rsatilmagan")

        container = await self._req("POST", f"{self.account_id}/media", data=params)
        cid = container["id"]
        if video_bytes:
            await self._rupload(container.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{self.version}/{cid}", video_bytes)
        await self._wait_ready(cid)
        pub = await self._req("POST", f"{self.account_id}/media_publish", data={"creation_id": cid})
        return pub["id"]

    async def _rupload(self, url: str, data: bytes):
        headers = {"Authorization": f"OAuth {self.token}", "offset": "0", "file_size": str(len(data))}
        async with self.session.post(url, headers=headers, data=data, timeout=aiohttp.ClientTimeout(total=600)) as r:
            body = await r.json(content_type=None)
            if r.status >= 400 or not (body or {}).get("success", True):
                raise IGError(f"Video yuklanmadi: {body}", status=r.status)

    async def _wait_ready(self, container_id: str, timeout: int = 600):
        waited = 0
        while waited < timeout:
            r = await self._req("GET", container_id, params={"fields": "status_code,status"})
            code = r.get("status_code")
            if code == "FINISHED":
                return
            if code in ("ERROR", "EXPIRED"):
                raise IGError(f"Instagram videoni qabul qilmadi: {r.get('status') or code}")
            await asyncio.sleep(6)
            waited += 6
        raise IGError("Video qayta ishlash vaqti tugadi (10 daqiqa)")

    # ---------------------------------------------------------------- statistika
    async def _total(self, metric: str, since: int, until: int):
        r = await self._req("GET", f"{self.account_id}/insights", params={
            "metric": metric, "period": "day", "metric_type": "total_value", "since": since, "until": until,
        })
        return r["data"][0]["total_value"]["value"]

    async def account_totals(self, since: int, until: int) -> dict:
        """Berilgan oraliq uchun akkaunt ko'rsatkichlari. Olinmaganlari None bo'ladi."""
        res = await asyncio.gather(*[self._total(m, since, until) for m in ACCOUNT_METRICS], return_exceptions=True)
        return {m: (None if isinstance(v, Exception) else v) for m, v in zip(ACCOUNT_METRICS, res)}

    async def follower_delta(self, since: int, until: int):
        """Oraliqdagi follower o'sishi (sof). Instagram faqat oxirgi 30 kunni beradi."""
        r = await self._req("GET", f"{self.account_id}/insights", params={
            "metric": "follower_count", "period": "day", "since": since, "until": until,
        })
        values = r["data"][0].get("values", [])
        return sum(v.get("value", 0) for v in values)

    async def media_insights(self, media_id: str) -> dict:
        try:
            r = await self._req("GET", f"{media_id}/insights", params={"metric": ",".join(REEL_METRICS)}, retries=2)
            return {d["name"]: d["values"][0]["value"] for d in r.get("data", [])}
        except IGError:
            pass
        # birlashtirilgan so'rov xato bersa, har birini alohida olamiz
        async def one(m):
            r = await self._req("GET", f"{media_id}/insights", params={"metric": m}, retries=1)
            return m, r["data"][0]["values"][0]["value"]

        res = await asyncio.gather(*[one(m) for m in REEL_METRICS], return_exceptions=True)
        return dict(x for x in res if not isinstance(x, Exception))


# ======================================================================
# AI XIZMATI (Gemini / OpenAI)
# ======================================================================
log = logging.getLogger("ai")

LANG_NAMES = {
    "uz": "o'zbek tilida (lotin yozuvida)",
    "ru": "rus tilida",
    "en": "ingliz tilida",
    "auto": "foydalanuvchi yozgan tilda",
}


class AIError(Exception):
    def __init__(self, message, retry=False):
        super().__init__(message)
        self.retry = retry


class AIService:
    def __init__(self, cfg, session: aiohttp.ClientSession):
        self.cfg = cfg
        self.session = session

    # ------------------------------------------------------------ prompt yordamchilari
    def system_prompt(self, st, extra: str = "") -> str:
        style = st.custom_prompt if (st.style == "custom" and st.custom_prompt) else STYLES.get(st.style, STYLES["friendly"])[1]
        lang = LANG_NAMES.get(st.language, LANG_NAMES["uz"])
        return (
            "Sen Instagram Business akkaunt egasining aqlli yordamchisisan. "
            f"{style}\nJavob tili: {lang}. {extra}"
        ).strip()

    # ------------------------------------------------------------ past darajadagi so'rov
    async def _complete(self, system: str, messages: list, temperature: float = 0.9, max_tokens: int = 1500) -> str:
        last = None
        for attempt in range(3):
            try:
                if self.cfg.ai_provider == "openai":
                    return await self._openai(system, messages, temperature, max_tokens)
                return await self._gemini(system, messages, temperature, max_tokens)
            except AIError as e:
                last = e
                if not e.retry:
                    break
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last = AIError(f"Tarmoq xatosi: {e}")
            await asyncio.sleep(2 ** (attempt + 1))
        raise last

    async def _gemini(self, system, messages, temperature, max_tokens) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.cfg.ai_model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [
                {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in messages
            ],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        async with self.session.post(url, json=body, headers={"x-goog-api-key": self.cfg.ai_key}) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                msg = (data or {}).get("error", {}).get("message", f"HTTP {r.status}")
                raise AIError(f"Gemini: {msg}", retry=r.status in (429, 500, 502, 503, 504))
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts).strip()
        except (KeyError, IndexError):
            raise AIError("Gemini javob bermadi (xavfsizlik filtri bo'lishi mumkin)")
        if not text:
            raise AIError("Gemini bo'sh javob qaytardi", retry=True)
        return text

    async def _openai(self, system, messages, temperature, max_tokens) -> str:
        body = {
            "model": self.cfg.ai_model,
            "messages": [{"role": "system", "content": system}] + messages,
            "temperature": temperature,
            "max_completion_tokens": max_tokens,
        }
        headers = {"Authorization": f"Bearer {self.cfg.ai_key}"}
        async with self.session.post("https://api.openai.com/v1/chat/completions", json=body, headers=headers) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                msg = (data or {}).get("error", {}).get("message", f"HTTP {r.status}")
                raise AIError(f"OpenAI: {msg}", retry=r.status in (429, 500, 502, 503, 504))
        text = (data["choices"][0]["message"].get("content") or "").strip()
        if not text:
            raise AIError("OpenAI bo'sh javob qaytardi", retry=True)
        return text

    # ------------------------------------------------------------ ochiq funksiyalar
    async def chat(self, st, history: list, user_text: str) -> str:
        messages = list(history) + [{"role": "user", "content": user_text}]
        return await self._complete(self.system_prompt(st), messages)

    async def comment_reply(self, st, comment: dict) -> str:
        avoid = ""
        if st.recent_replies:
            avoid = "\nOxirgi javoblaring (ularni takrorlama, boshqacha yoz):\n- " + "\n- ".join(st.recent_replies)
        system = self.system_prompt(
            st,
            "Instagram izohiga javob yozasan: 1-2 qisqa gap (200 belgigacha), tabiiy va insoniy. "
            "Har safar boshqacha so'z va tuzilma ishlat, shablon takrorlama. Hashtag yozma, emoji 0-2 ta. "
            "Narx, va'da yoki shaxsiy ma'lumot berma; kerak bo'lsa DM ga yo'nalt. "
            "Faqat javob matnini qaytar, tushuntirish yoki qo'shtirnoq qo'shma.",
        )
        prompt = (
            f"Post tavsifi: {comment.get('media_caption') or '(yo‘q)'}\n"
            f"Izoh muallifi: @{comment.get('username')}\n"
            f"Izoh: {comment.get('text')}{avoid}"
        )
        text = await self._complete(system, [{"role": "user", "content": prompt}], temperature=1.0, max_tokens=400)
        return text.strip().strip('"“”').strip()[:400]

    async def caption(self, st, description: str) -> str:
        system = self.system_prompt(
            st,
            "Instagram Reels uchun caption yoz: 1) diqqatni tortuvchi birinchi qator, 2) 2-3 qisqa gap, "
            "3) bitta chaqiriq (CTA), 4) oxirida 3-6 ta mos hashtag. Faqat caption matnini qaytar.",
        )
        return await self._complete(system, [{"role": "user", "content": f"Video haqida: {description}"}], temperature=0.9)

    async def analyze(self, st, data_text: str) -> str:
        system = self.system_prompt(
            st,
            "Sen Instagram analitigisan. Berilgan raqamlar asosida 6-8 qatorda qisqa tahlil yoz: "
            "nima yaxshi ishlayapti, qaysi mavzu/format ko'proq ko'rilgan, qaysi kun va soatda joylash foydaliroq "
            "va 3 ta aniq tavsiya. Ma'lumot kam bo'lsa, buni ochiq ayt va taxmin qilma.",
        )
        return await self._complete(system, [{"role": "user", "content": data_text}], temperature=0.5, max_tokens=1200)


# ======================================================================
# TELEGRAM BOT
# ======================================================================
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

cfg = load_config()
TZ = ZoneInfo(cfg.tz)
st = BotState(cfg)
bot: Bot = None
ig: InstagramClient = None
ai: AIService = None

# ============================================================ yordamchilar
def esc(t) -> str:
    return html.escape(str(t if t is not None else ""))


def ikb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


BTN_TODAY, BTN_WEEK = "📊 Bugungi statistika", "📈 Haftalik hisobot"
BTN_TOP, BTN_AI = "🏆 Eng yaxshi videolar", "🧠 AI tahlil"
BTN_COMM, BTN_POST = "💬 Izohlarni tekshirish", "🎬 Video joylash"
BTN_QUEUE, BTN_SET = "🗓 Navbat", "⚙️ Sozlamalar"
BTN_CLEAR = "🧹 Suhbatni tozalash"
MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_TODAY), KeyboardButton(text=BTN_WEEK)],
        [KeyboardButton(text=BTN_TOP), KeyboardButton(text=BTN_AI)],
        [KeyboardButton(text=BTN_COMM), KeyboardButton(text=BTN_POST)],
        [KeyboardButton(text=BTN_QUEUE), KeyboardButton(text=BTN_SET)],
        [KeyboardButton(text=BTN_CLEAR)],
    ],
    resize_keyboard=True,
)

MENU_TEXTS = {BTN_TODAY, BTN_WEEK, BTN_TOP, BTN_AI, BTN_COMM, BTN_POST, BTN_QUEUE, BTN_SET, BTN_CLEAR}
_last_err = 0.0


async def notify_admins(text: str, reply_markup=None):
    for aid in cfg.admin_ids:
        try:
            await bot.send_message(aid, text, reply_markup=reply_markup, link_preview_options=LinkPreviewOptions(is_disabled=True))
        except Exception as e:  # admin botni bloklagan bo'lishi mumkin
            log.warning("Adminga xabar yuborilmadi (%s): %s", aid, e)


async def report_error(where: str, exc: Exception):
    """Xatoni logga yozadi va adminlarga (minutiga 1 martadan ko'p emas) xabar beradi."""
    global _last_err
    log.error("Xato [%s]: %s", where, exc, exc_info=exc)
    if time.time() - _last_err > 60:
        _last_err = time.time()
        await notify_admins(f"⚠️ <b>Xato</b> ({esc(where)}):\n<code>{esc(str(exc))[:600]}</code>")


def friendly_err(e: Exception) -> str:
    if isinstance(e, IGError):
        return f"Instagram: {e}"
    if isinstance(e, AIError):
        return f"AI: {e}"
    return str(e)


class IsAdmin(BaseFilter):
    async def __call__(self, event) -> bool:
        u = getattr(event, "from_user", None)
        return bool(u and u.id in cfg.admin_ids)


admin = Router()
admin.message.filter(IsAdmin())
admin.callback_query.filter(IsAdmin())
chat = Router()


class Post(StatesGroup):
    caption = State()
    ai_desc = State()
    when = State()


class Cfg(StatesGroup):
    prompt = State()
    stopwords = State()


class Reply(StatesGroup):
    manual = State()


# ============================================================ start / menyu
WELCOME = ("👋 <b>Instagram boshqaruv boti</b>\n\nPastdagi menyudan foydalaning yoki istalgan savolni yozing — AI javob beradi.\n"
           "Video yuborsangiz (yoki ochiq video havolasi), uni Reels qilib joylashga tayyorlayman.")


@admin.message(CommandStart())
@admin.message(Command("menu"))
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(WELCOME, reply_markup=MAIN_MENU)


@admin.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Bekor qilindi.", reply_markup=MAIN_MENU)


@admin.message(Command("status"))
async def cmd_status(m: Message):
    await m.answer(await connection_report())


async def connection_report() -> str:
    lines = [f"🤖 AI: <code>{esc(cfg.ai_provider)}</code> / <code>{esc(cfg.ai_model)}</code>"]
    try:
        info = await ig.account_info()
        lines.insert(0, f"✅ Instagram: <b>@{esc(info.get('username'))}</b> — {esc(info.get('followers_count'))} follower, {esc(info.get('media_count'))} post")
    except Exception as e:
        lines.insert(0, f"❌ Instagram ulanmadi: <code>{esc(friendly_err(e))}</code>")
    if cfg.meta_app_id:
        lines.append(f"Meta App ID: <code>{esc(cfg.meta_app_id)}</code>")
    return "\n".join(lines)


@chat.message(CommandStart())
async def cmd_start_public(m: Message):
    await m.answer("Salom! Savolingizni yozing, men javob beraman. 🙂")


# ============================================================ statistika
LABELS = [("reach", "👁 Qamrov"), ("views", "▶️ Ko'rishlar"), ("profile_views", "👤 Profil ko'rishlari"),
          ("accounts_engaged", "🔥 Faol akkauntlar"), ("total_interactions", "🤝 Interaksiyalar"),
          ("likes", "❤️ Layklar"), ("comments", "💬 Izohlar"), ("shares", "🔁 Ulashishlar"), ("saves", "🔖 Saqlashlar")]


def pct(cur, prev) -> str:
    if cur is None or not prev:
        return ""
    d = (cur - prev) / prev * 100
    return f" {'🔺' if d > 0 else '🔻' if d < 0 else '➖'}{abs(d):.0f}%"


def _ok(x):
    return None if isinstance(x, Exception) else x


async def build_stats(title: str, cur: tuple, prev: tuple, prev_label: str):
    c, p, info, fd = await asyncio.gather(
        ig.account_totals(*cur), ig.account_totals(*prev), ig.account_info(), ig.follower_delta(*cur), return_exceptions=True)
    if isinstance(info, Exception):
        raise info
    c, p, fd = _ok(c) or {}, _ok(p) or {}, _ok(fd)
    html_lines, plain = [f"<b>{title}</b>", f"@{esc(info.get('username'))} · {info.get('followers_count')} follower"], [title]
    got = False
    for key, label in LABELS:
        v = c.get(key)
        if v is None:
            continue
        got = True
        html_lines.append(f"{label}: <b>{v}</b>{pct(v, p.get(key))}")
        plain.append(f"{label}: {v} (oldingi: {p.get(key)})")
    if fd is not None:
        html_lines.append(f"➕ Follower o'zgarishi: <b>{fd:+d}</b>")
        plain.append(f"Follower o'zgarishi: {fd:+d}")
    if not got:
        html_lines.append("\nKo'rsatkichlar olinmadi. Tokenda <i>insights</i> ruxsati borligini tekshiring.")
    else:
        html_lines.append(f"\n<i>Foiz: {prev_label} bilan solishtirma</i>")
    return "\n".join(html_lines), "\n".join(plain)


def today_ranges():
    now = int(time.time())
    midnight = int(datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    return (midnight, now), (midnight - 86400, midnight)


def week_ranges():
    now = int(time.time())
    return (now - 7 * 86400, now), (now - 14 * 86400, now - 7 * 86400)


async def top_reels(limit: int = 10) -> list:
    media = await ig.get_media(30)
    reels = [x for x in media if x.get("media_product_type") == "REELS" or x.get("media_type") == "VIDEO"][:limit]
    sem = asyncio.Semaphore(4)

    async def one(x):
        async with sem:
            x["ins"] = await ig.media_insights(x["id"])

    await asyncio.gather(*[one(x) for x in reels])
    return sorted(reels, key=lambda x: x["ins"].get("views") or x["ins"].get("reach") or 0, reverse=True)


def reel_local_time(x) -> str:
    try:
        return datetime.strptime(x["timestamp"], "%Y-%m-%dT%H:%M:%S%z").astimezone(TZ).strftime("%a %H:%M, %d.%m")
    except Exception:
        return "?"


def reel_line(i: int, x: dict) -> str:
    ins = x["ins"]
    cap = (x.get("caption") or "(captionsiz)").replace("\n", " ")[:50]
    return (f"{i}. <a href=\"{esc(x.get('permalink'))}\">{esc(cap)}</a> · {reel_local_time(x)}\n"
            f"   ▶️{ins.get('views', '-')} 👁{ins.get('reach', '-')} ❤️{ins.get('likes', '-')} "
            f"💬{ins.get('comments', '-')} 🔁{ins.get('shares', '-')} 🔖{ins.get('saved', '-')}")


@admin.message(F.text == BTN_TODAY)
async def stats_today(m: Message, state: FSMContext):
    await state.clear()
    wait = await m.answer("⏳ Statistika olinmoqda…")
    try:
        text, _ = await build_stats("📊 Bugungi statistika", *today_ranges(), "kecha (to'liq kun)")
        await wait.edit_text(text)
    except Exception as e:
        await wait.edit_text(f"❌ <code>{esc(friendly_err(e))}</code>")


@admin.message(F.text == BTN_WEEK)
async def stats_week(m: Message, state: FSMContext):
    await state.clear()
    wait = await m.answer("⏳ Hisobot tayyorlanmoqda…")
    try:
        text, _ = await build_stats("📈 Haftalik hisobot (7 kun)", *week_ranges(), "oldingi 7 kun")
        await wait.edit_text(text)
    except Exception as e:
        await wait.edit_text(f"❌ <code>{esc(friendly_err(e))}</code>")


@admin.message(F.text == BTN_TOP)
async def stats_top(m: Message, state: FSMContext):
    await state.clear()
    wait = await m.answer("⏳ Videolar tahlil qilinmoqda…")
    try:
        reels = await top_reels()
        if not reels:
            return await wait.edit_text("Videolar topilmadi.")
        await wait.edit_text("🏆 <b>Eng yaxshi videolar</b> (ko'rishlar bo'yicha)\n\n" + "\n\n".join(reel_line(i, x) for i, x in enumerate(reels[:5], 1)))
    except Exception as e:
        await wait.edit_text(f"❌ <code>{esc(friendly_err(e))}</code>")


@admin.message(F.text == BTN_AI)
async def stats_ai(m: Message, state: FSMContext):
    await state.clear()
    wait = await m.answer("⏳ Ma'lumot yig'ilmoqda va AI tahlil qilmoqda…")
    try:
        _, plain = await build_stats("Haftalik ko'rsatkichlar (7 kun)", *week_ranges(), "oldingi 7 kun")
        reels = await top_reels()
        lines = [f"{i}. [{reel_local_time(x)}] {(x.get('caption') or '')[:80]!r} | {x['ins']}" for i, x in enumerate(reels, 1)]
        data = plain + "\n\nOxirgi videolar (joylangan vaqti, caption, ko'rsatkichlar):\n" + "\n".join(lines)
        answer = await ai.analyze(st, data)
        await wait.edit_text("🧠 <b>AI tahlil</b>\n\n" + esc(answer)[:3800])
    except Exception as e:
        await wait.edit_text(f"❌ <code>{esc(friendly_err(e))}</code>")


# ============================================================ izohlar
def parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")
    except Exception:
        return None


def comment_card(c: dict, note: str = "") -> str:
    return (f"💬 <b>Yangi izoh</b> — @{esc(c.get('username'))}\n«{esc(c.get('text'))}»\n"
            f"<a href=\"{esc(c.get('media_permalink'))}\">Postni ochish</a>{note}")


async def notify_comment(c: dict, note: str = ""):
    st.add_pending(c)
    cid = c["id"]
    kb = ikb([[("🤖 AI javob yuborish", f"ci:ai:{cid}")], [("✍️ O'zim yozaman", f"ci:me:{cid}"), ("🙈 O'tkazib yuborish", f"ci:skip:{cid}")]])
    await notify_admins(comment_card(c, note), reply_markup=kb)


async def auto_reply(c: dict):
    text = await ai.comment_reply(st, c)
    await ig.reply_comment(c["id"], text)
    st.recent_replies.append(text)
    await notify_admins(f"🤖 <b>Avto-javob</b> → @{esc(c.get('username'))}\n«{esc(c.get('text'))}»\n↪️ {esc(text)}")


async def check_comments() -> int:
    if st.own_username is None:
        st.own_username = ((await ig.account_info()).get("username") or "").lower()
    comments = await ig.recent_comments(cfg.media_scan, 30)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=cfg.comment_max_age_h)
    new = []
    for c in comments:
        cid = c["id"]
        if cid in st.seen:
            continue
        if (c.get("username") or "").lower() == st.own_username:
            st.mark_seen(cid)
            continue
        ts = parse_ts(c.get("timestamp"))
        if ts and ts < cutoff:
            continue
        # bot qayta ishga tushganda ham ikki marta javob bermaslik: bizning javobimiz bormi?
        replies = (c.get("replies") or {}).get("data") or []
        if any((r.get("username") or "").lower() == st.own_username for r in replies):
            st.mark_seen(cid)
            continue
        new.append(c)
    new.sort(key=lambda c: c.get("timestamp") or "")
    for c in new[:15]:
        st.mark_seen(c["id"])
        low = (c.get("text") or "").lower()
        if any(w in low for w in st.stop_words):
            await notify_comment(c, "\n⛔ <i>Taqiqlangan so'z bor — avto-javob berilmadi.</i>")
        elif st.auto_reply:
            try:
                await auto_reply(c)
                await asyncio.sleep(5)  # tabiiyroq ko'rinishi va limitlarga tushmaslik uchun
            except Exception as e:
                await notify_comment(c, f"\n⚠️ <i>Avto-javob xatosi: {esc(friendly_err(e))[:200]}</i>")
        else:
            await notify_comment(c)
    return len(new[:15])


async def comments_loop():
    await asyncio.sleep(10)
    while True:
        try:
            await check_comments()
        except Exception as e:
            await report_error("izohlarni tekshirish", e)
        await asyncio.sleep(cfg.poll_interval)


@admin.message(F.text == BTN_COMM)
async def btn_comments(m: Message, state: FSMContext):
    await state.clear()
    wait = await m.answer("⏳ Izohlar tekshirilmoqda…")
    try:
        n = await check_comments()
        await wait.edit_text(f"✅ Tekshirildi. Yangi izohlar: <b>{n}</b>" + ("" if n else "\nHozircha yangi izoh yo'q."))
    except Exception as e:
        await wait.edit_text(f"❌ <code>{esc(friendly_err(e))}</code>")


@admin.callback_query(F.data.startswith("ci:"))
async def cb_comment(cq: CallbackQuery, state: FSMContext):
    _, action, cid = cq.data.split(":", 2)
    c = st.pending.get(cid)
    if not c:
        return await cq.answer("Bu izoh eskirgan yoki allaqachon ko'rilgan. «Izohlarni tekshirish»ni bosing.", show_alert=True)
    if action == "skip":
        st.pending.pop(cid, None)
        await cq.message.edit_reply_markup(reply_markup=None)
        return await cq.answer("O'tkazib yuborildi")
    if action == "me":
        await state.set_state(Reply.manual)
        await state.update_data(cid=cid)
        await cq.message.answer("✍️ Javob matnini yozing (bekor qilish: /cancel):")
        return await cq.answer()
    if action == "ai":
        await cq.answer("AI yozmoqda…")
        try:
            text = await ai.comment_reply(st, c)
            await ig.reply_comment(cid, text)
            st.recent_replies.append(text)
            st.pending.pop(cid, None)
            await cq.message.edit_text(cq.message.html_text + f"\n\n✅ <b>Yuborildi:</b> {esc(text)}")
        except Exception as e:
            await cq.message.answer(f"❌ <code>{esc(friendly_err(e))}</code>")


@admin.message(Reply.manual, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def manual_reply(m: Message, state: FSMContext):
    cid = (await state.get_data()).get("cid")
    await state.clear()
    try:
        await ig.reply_comment(cid, m.text)
        st.pending.pop(cid, None)
        await m.answer("✅ Javob yuborildi.", reply_markup=MAIN_MENU)
    except Exception as e:
        await m.answer(f"❌ <code>{esc(friendly_err(e))}</code>")


# ============================================================ video (Reels) joylash
URL_RE = r"^https?://\S+$"


async def start_post(m: Message, state: FSMContext, source: dict):
    await state.clear()
    await state.update_data(source=source, caption="", desc="")
    await m.answer("🎬 Video qabul qilindi. Caption (izoh matni) qanday bo'lsin?",
                   reply_markup=ikb([[("✍️ Qo'lda yozaman", "pc:manual"), ("🤖 AI yozsin", "pc:ai")], [("➡️ Captionsiz", "pc:none"), ("❌ Bekor", "pv:cancel")]]))


@admin.message(F.text == BTN_POST)
async def btn_post(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🎬 Video faylni yuboring (20 MB gacha) yoki ochiq video havolasini (https://…mp4) yozing.")


@admin.message(F.video | (F.document & F.document.mime_type.startswith("video/")))
async def got_video(m: Message, state: FSMContext):
    await start_post(m, state, {"type": "file", "file_id": (m.video or m.document).file_id})


@admin.message(StateFilter(None), F.text.regexp(URL_RE))
async def got_url(m: Message, state: FSMContext):
    await start_post(m, state, {"type": "url", "url": m.text.strip()})


async def show_preview(m: Message, state: FSMContext):
    d = await state.get_data()
    kb = ikb([[("🚀 Hozir joylash", "pv:now"), ("🕒 Rejalashtirish", "pv:sched")],
              [("🔄 AI qayta yozsin", "pv:regen"), ("✍️ Captionni o'zgartirish", "pv:edit")], [("❌ Bekor", "pv:cancel")]])
    await m.answer(f"📝 <b>Caption:</b>\n{esc(d.get('caption')) or '<i>(bo‘sh)</i>'}", reply_markup=kb)


@admin.callback_query(F.data.startswith("pc:"))
async def cb_caption_choice(cq: CallbackQuery, state: FSMContext):
    action = cq.data.split(":")[1]
    await cq.answer()
    if action == "manual":
        await state.set_state(Post.caption)
        await cq.message.answer("✍️ Caption matnini yozing:")
    elif action == "ai":
        await state.set_state(Post.ai_desc)
        await cq.message.answer("🤖 Video nima haqida? Qisqa yozing (mavzu, maqsad, auditoriya):")
    else:
        await state.update_data(caption="")
        await show_preview(cq.message, state)


@admin.message(Post.caption, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def post_caption(m: Message, state: FSMContext):
    await state.set_state(None)
    await state.update_data(caption=m.text)
    await show_preview(m, state)


@admin.message(Post.ai_desc, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def post_ai_desc(m: Message, state: FSMContext):
    wait = await m.answer("🤖 Caption yozilmoqda…")
    try:
        caption = await ai.caption(st, m.text)
    except Exception as e:
        return await wait.edit_text(f"❌ <code>{esc(friendly_err(e))}</code>\nQayta urinib ko'ring yoki /cancel.")
    await state.set_state(None)
    await state.update_data(caption=caption[:2200], desc=m.text)
    await wait.delete()
    await show_preview(m, state)


@admin.callback_query(F.data.startswith("pv:"))
async def cb_preview(cq: CallbackQuery, state: FSMContext):
    action = cq.data.split(":")[1]
    d = await state.get_data()
    if action == "cancel":
        await state.clear()
        await cq.message.edit_reply_markup(reply_markup=None)
        return await cq.answer("Bekor qilindi")
    if not d.get("source"):
        return await cq.answer("Sessiya eskirgan, videoni qayta yuboring.", show_alert=True)
    await cq.answer()
    if action == "edit":
        await state.set_state(Post.caption)
        await cq.message.answer("✍️ Yangi caption matnini yozing:")
    elif action == "regen":
        if d.get("desc"):
            wait = await cq.message.answer("🤖 Qayta yozilmoqda…")
            try:
                await state.update_data(caption=(await ai.caption(st, d["desc"]))[:2200])
                await wait.delete()
                await show_preview(cq.message, state)
            except Exception as e:
                await wait.edit_text(f"❌ <code>{esc(friendly_err(e))}</code>")
        else:
            await state.set_state(Post.ai_desc)
            await cq.message.answer("🤖 Video nima haqida? Qisqa yozing:")
    elif action == "sched":
        await state.set_state(Post.when)
        await cq.message.answer(f"🕒 Vaqtni yozing: <code>2026-12-10 18:30</code> yoki <code>10.12.2026 18:30</code>\n(vaqt zonasi: {esc(cfg.tz)})")
    elif action == "now":
        await cq.message.edit_reply_markup(reply_markup=None)
        item = {"source": d["source"], "caption": d.get("caption", "")}
        await state.clear()
        status = await cq.message.answer("⏳ Instagramga yuklanmoqda… (1-3 daqiqa olishi mumkin)")
        await do_publish(item, status)


@admin.message(Post.when, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def post_when(m: Message, state: FSMContext):
    run_at = None
    for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
        try:
            run_at = datetime.strptime(m.text.strip(), fmt).replace(tzinfo=TZ)
            break
        except ValueError:
            continue
    if not run_at:
        return await m.answer("Format noto'g'ri. Masalan: <code>2026-12-10 18:30</code>")
    if run_at <= datetime.now(TZ) + timedelta(minutes=1):
        return await m.answer("Vaqt kelajakda bo'lishi kerak.")
    d = await state.get_data()
    await state.clear()
    st.queue.append({"id": st.next_id, "run_at": run_at.astimezone(timezone.utc), "source": d["source"], "caption": d.get("caption", "")})
    st.next_id += 1
    await m.answer(f"✅ Rejalashtirildi: <b>{run_at.strftime('%d.%m.%Y %H:%M')}</b>\n"
                   "ℹ️ Navbat xotirada saqlanadi: bot qayta ishga tushsa, u tozalanadi.", reply_markup=MAIN_MENU)


async def do_publish(item: dict, status: Message = None):
    try:
        src = item["source"]
        if src["type"] == "url":
            media_id = await ig.publish_reel(caption=item["caption"], video_url=src["url"])
        else:
            buf = await bot.download(src["file_id"])
            media_id = await ig.publish_reel(caption=item["caption"], video_bytes=buf.read())
        link = await ig.permalink(media_id)
        text = f"✅ <b>Reels joylandi!</b>\n{esc(link)}"
        if status:
            await status.edit_text(text)
        else:
            await notify_admins("🗓 Rejalashtirilgan video joylandi.\n" + text)
    except Exception as e:
        msg = friendly_err(e)
        if "too big" in msg.lower():
            msg = "Fayl Telegram limitidan (20 MB) katta. Videoni ochiq havola sifatida yuboring."
        text = f"❌ <b>Video joylanmadi:</b>\n<code>{esc(msg)[:600]}</code>"
        if status:
            await status.edit_text(text)
        else:
            await notify_admins(text)
        log.error("Publish xatosi: %s", e, exc_info=e)


async def scheduler_loop():
    while True:
        try:
            now = datetime.now(timezone.utc)
            due = [i for i in st.queue if i["run_at"] <= now]
            for item in due:
                st.queue.remove(item)
                await do_publish(item)
        except Exception as e:
            await report_error("rejalashtiruvchi", e)
        await asyncio.sleep(20)


@admin.message(F.text == BTN_QUEUE)
async def btn_queue(m: Message, state: FSMContext):
    await state.clear()
    if not st.queue:
        return await m.answer("🗓 Navbat bo'sh.")
    lines, rows = [], []
    for i in sorted(st.queue, key=lambda x: x["run_at"]):
        when = i["run_at"].astimezone(TZ).strftime("%d.%m %H:%M")
        lines.append(f"#{i['id']} · {when} · {esc((i['caption'] or '(captionsiz)')[:40])}")
        rows.append([(f"❌ #{i['id']} ni bekor qilish", f"sq:{i['id']}")])
    await m.answer("🗓 <b>Navbat</b>\n" + "\n".join(lines), reply_markup=ikb(rows))


@admin.callback_query(F.data.startswith("sq:"))
async def cb_queue_cancel(cq: CallbackQuery):
    qid = int(cq.data.split(":")[1])
    st.queue = [i for i in st.queue if i["id"] != qid]
    await cq.answer(f"#{qid} bekor qilindi")
    await cq.message.edit_reply_markup(reply_markup=None)


# ============================================================ sozlamalar
def settings_text() -> str:
    style = STYLES[st.style][0]
    return ("⚙️ <b>Sozlamalar</b>\n"
            f"Avto-javob: <b>{'ON ✅' if st.auto_reply else 'OFF ⛔'}</b>\n"
            f"AI uslubi: <b>{style}</b>\n"
            f"Javob tili: <b>{st.language}</b>\n"
            f"Stop-so'zlar: <b>{esc(', '.join(sorted(st.stop_words)) or '—')}</b>")


def settings_kb() -> InlineKeyboardMarkup:
    keys = list(STYLES)
    style_rows = [[(("• " if k == st.style else "") + STYLES[k][0], f"set:style:{k}") for k in keys[i:i + 2]] for i in range(0, len(keys), 2)]
    lang_row = [(("• " if st.language == c else "") + c.upper(), f"set:lang:{c}") for c in ("uz", "ru", "en", "auto")]
    return ikb([[(f"Avto-javob: {'ON → OFF qilish' if st.auto_reply else 'OFF → ON qilish'}", "set:auto")]] + style_rows + [lang_row,
                [("✍️ Maxsus prompt", "set:prompt"), ("⛔ Stop-so'zlar", "set:stop")], [("🔎 Ulanishni tekshirish", "set:check")]])


@admin.message(F.text == BTN_SET)
async def btn_settings(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(settings_text(), reply_markup=settings_kb())


@admin.callback_query(F.data.startswith("set:"))
async def cb_settings(cq: CallbackQuery, state: FSMContext):
    parts = cq.data.split(":")
    action = parts[1]
    if action == "auto":
        st.auto_reply = not st.auto_reply
    elif action == "style":
        st.style = parts[2]
        if st.style == "custom" and not st.custom_prompt:
            await state.set_state(Cfg.prompt)
            await cq.message.answer("✍️ Maxsus system promptni yozing (AI qanday gapirishi kerak):")
    elif action == "lang":
        st.language = parts[2]
    elif action == "prompt":
        await state.set_state(Cfg.prompt)
        await cq.answer()
        return await cq.message.answer("✍️ Maxsus system promptni yozing (AI qanday gapirishi kerak):")
    elif action == "stop":
        await state.set_state(Cfg.stopwords)
        await cq.answer()
        return await cq.message.answer("⛔ Stop-so'zlarni vergul bilan yozing. O'chirish uchun oldiga «-» qo'ying (<code>-so'z</code>), hammasini tozalash: <code>tozalash</code>")
    elif action == "check":
        await cq.answer("Tekshirilmoqda…")
        return await cq.message.answer(await connection_report())
    await cq.answer()
    try:
        await cq.message.edit_text(settings_text(), reply_markup=settings_kb())
    except Exception:
        pass


@admin.message(Cfg.prompt, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def set_prompt(m: Message, state: FSMContext):
    st.custom_prompt, st.style = m.text.strip(), "custom"
    await state.clear()
    await m.answer("✅ Maxsus prompt saqlandi (bot qayta ishga tushguncha).", reply_markup=MAIN_MENU)


@admin.message(Cfg.stopwords, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def set_stopwords(m: Message, state: FSMContext):
    txt = m.text.strip()
    if txt.lower() == "tozalash":
        st.stop_words.clear()
    else:
        for w in re.split(r"[,\n]+", txt):
            w = w.strip().lower()
            if w.startswith("-"):
                st.stop_words.discard(w[1:].strip())
            elif w:
                st.stop_words.add(w)
    await state.clear()
    await m.answer(f"✅ Stop-so'zlar: {esc(', '.join(sorted(st.stop_words)) or '—')}", reply_markup=MAIN_MENU)


# ============================================================ AI suhbat
_last_msg = {}


@admin.message(F.text == BTN_CLEAR)
@chat.message(F.text == BTN_CLEAR)
async def clear_history(m: Message, state: FSMContext):
    await state.clear()
    st.history.pop(m.from_user.id, None)
    await m.answer("🧹 Suhbat tarixi tozalandi.")


@chat.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def ai_chat(m: Message):
    uid = m.from_user.id
    is_admin = uid in cfg.admin_ids
    if not is_admin and not cfg.public_ai:
        return await m.answer("Bu bot yopiq.")
    if not is_admin and time.time() - _last_msg.get(uid, 0) < 3:
        return
    _last_msg[uid] = time.time()
    await bot.send_chat_action(m.chat.id, "typing")
    hist = st.history.setdefault(uid, deque(maxlen=12))  # oxirgi ~6 juftlik
    try:
        answer = await ai.chat(st, list(hist), m.text)
    except Exception as e:
        return await m.answer(f"❌ <code>{esc(friendly_err(e))}</code>")
    hist.append({"role": "user", "content": m.text})
    hist.append({"role": "assistant", "content": answer})
    await m.answer(esc(answer)[:4000])


# ============================================================ xatolar, health, ishga tushirish
async def on_error(event: ErrorEvent):
    await report_error("handler", event.exception)
    return True


async def start_web():
    async def health(_):
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", cfg.port).start()
    log.info("Health-check %s portda ishlayapti", cfg.port)
    return runner


async def self_ping(session: aiohttp.ClientSession):
    """Render bepul tarifida 15 daqiqa so'rovsiz qolsa servis uxlaydi: o'z-o'zini uyg'otib turamiz.
    (Qo'shimcha ishonch uchun UptimeRobot'dan ham /health ga ping qo'yish tavsiya etiladi.)"""
    if not cfg.external_url:
        return
    while True:
        await asyncio.sleep(600)
        try:
            async with session.get(cfg.external_url.rstrip("/") + "/health"):
                pass
        except Exception as e:
            log.warning("Self-ping xatosi: %s", e)


async def main():
    global bot, ig, ai
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90))
    bot = Bot(cfg.telegram_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    ig, ai = InstagramClient(cfg, session), AIService(cfg, session)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin)
    dp.include_router(chat)
    dp.errors.register(on_error)

    runner = await start_web()
    tasks = [asyncio.create_task(t) for t in (comments_loop(), scheduler_loop(), self_ping(session))]
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        log.info("Bot ishga tushdi")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for t in tasks:
            t.cancel()
        await runner.cleanup()
        await session.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
