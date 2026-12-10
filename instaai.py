"""Instagram boshqaruv boti (@isamu_ww) — BITTA FAYL. Render Web Service uchun.

aiogram v3, polling + /health. Baza yo'q: hamma sozlama muhit o'zgaruvchilarida (Render Environment).

MAJBURIY: TELEGRAM_BOT_TOKEN, ADMIN_TELEGRAM_IDS (vergul bilan), INSTAGRAM_ACCESS_TOKEN,
          INSTAGRAM_ACCOUNT_ID, AI_API_KEY
IXTIYORIY: AI_PROVIDER (gemini|openai), AI_MODEL, META_APP_ID, TZ_NAME, POLL_INTERVAL, AUTO_REPLY_DEFAULT,
           REPLY_LANGUAGE (uz|ru|en|auto), STOP_WORDS, PUBLIC_AI, COMMENT_MAX_AGE_HOURS, GRAPH_VERSION,
           IG_GRAPH_HOST, CATBOX_USERHASH, DM_MODE (off|ai|fixed), DM_POLL_INTERVAL, FACEBOOK_PAGE_ID
QO'SHIMCHA (extras.py): DAILY_REPORT, WEEKLY_REPORT, HIDE_SPAM, REPORT_HOUR

Video: bot videoni Catbox'ga yuklaydi -> to'g'ridan-to'g'ri .mp4 havola -> Instagram shu havoladan oladi.
Render: Build `pip install -r requirements.txt`, Start `python instaai.py`, Health Check Path `/health`.
"""

import asyncio
import html
import json
import logging
import os
import re
import sys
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
from aiogram.exceptions import TelegramBadRequest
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
    catbox_userhash: str
    dm_poll_interval: int
    fb_page_id: str
    dm_default_mode: str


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
        catbox_userhash=_env("CATBOX_USERHASH"),
        dm_poll_interval=max(15, int(_env("DM_POLL_INTERVAL", "30"))),
        fb_page_id=_env("FACEBOOK_PAGE_ID"),
        dm_default_mode=(_env("DM_MODE", "off").lower() if _env("DM_MODE", "off").lower() in ("off", "ai", "fixed") else "off"),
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
        self.history = {}                      # user_id -> deque (qisqa suhbat konteksti)
        self.seen = OrderedDict()              # ko'rib chiqilgan izoh ID lari
        self.pending = OrderedDict()           # admin javobini kutayotgan izohlar
        self.recent_replies = deque(maxlen=8)  # takrorlanmaslik uchun oxirgi javoblar
        self.queue = []                        # rejalashtirilgan videolar
        self.next_id = 1
        self.own_username = None
        self.dm_mode = cfg.dm_default_mode        # off | ai | fixed
        self.dm_fixed = ""                        # o'zi belgilagan javob matni
        self.dm_seen = OrderedDict()              # ko'rib chiqilgan DM ID lari
        self.dm_primed = False                    # birinchi skanerda eski xabarlarga javob bermaslik
        self.dm_err = False                       # xato haqida bir marta xabar berish

    def mark_seen(self, cid: str):
        self.seen[cid] = True
        while len(self.seen) > 3000:
            self.seen.popitem(last=False)

    def mark_dm_seen(self, mid: str):
        self.dm_seen[mid] = True
        while len(self.dm_seen) > 3000:
            self.dm_seen.popitem(last=False)

    def add_pending(self, comment: dict):
        self.pending[comment["id"]] = comment
        while len(self.pending) > 200:
            self.pending.popitem(last=False)


# ======================================================================
# CATBOX (video -> to'g'ridan-to'g'ri MP4 havola)
# ======================================================================
CATBOX_API = "https://catbox.moe/user/api.php"
LITTERBOX_API = "https://litterbox.catbox.moe/resources/internals/api.php"
DIRECT_MP4_RE = re.compile(r"^https://(files|litter)\.catbox\.moe/[\w.\-]+\.mp4$", re.I)
MAX_VIDEO_BYTES = 200 * 1024 * 1024  # Catbox limiti


# ======================================================================
# INSTAGRAM GRAPH API KLIENTI
# ======================================================================
log = logging.getLogger("bot")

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


async def _catbox_post(session: aiohttp.ClientSession, url: str, data: bytes, filename: str, extra: dict) -> str:
    form = aiohttp.FormData()
    for k, v in extra.items():
        form.add_field(k, v)
    form.add_field("fileToUpload", data, filename=filename, content_type="video/mp4")
    async with session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=600)) as r:
        text = (await r.text()).strip()
        status = r.status
    if status != 200 or not text.startswith("https://"):
        raise IGError(f"{text[:200] or 'HTTP ' + str(status)}")
    return text


async def upload_to_catbox(session: aiohttp.ClientSession, data: bytes, userhash: str = "") -> str:
    """Videoni Catbox'ga yuklaydi va to'g'ridan-to'g'ri .mp4 havolani qaytaradi.
    Catbox ishlamasa, Litterbox (72 soatlik vaqtinchalik) ga o'tadi."""
    if len(data) > MAX_VIDEO_BYTES:
        raise IGError("Video 200 MB dan katta — Catbox qabul qilmaydi.")
    extra = {"reqtype": "fileupload"}
    if userhash:
        extra["userhash"] = userhash
    errors = []
    for attempt in range(2):
        try:
            url = await _catbox_post(session, CATBOX_API, data, "reel.mp4", extra)
            log.info("Catbox havola: %s", url)
            return url
        except (IGError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            errors.append(f"catbox: {e}")
            await asyncio.sleep(3)
    try:
        url = await _catbox_post(session, LITTERBOX_API, data, "reel.mp4", {"reqtype": "fileupload", "time": "72h"})
        log.info("Litterbox havola: %s", url)
        return url
    except (IGError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        errors.append(f"litterbox: {e}")
    raise IGError("Video yuklanmadi — " + " | ".join(errors)[:300])


class InstagramClient:
    def __init__(self, cfg, session: aiohttp.ClientSession):
        self.cfg = cfg
        self.session = session
        self.account_id = cfg.ig_account_id
        self.token = cfg.ig_token
        self.version = cfg.graph_version
        self.base = f"{cfg.graph_host}/{cfg.graph_version}"
        self._page = None  # (page_id, page_token) — DM uchun

    # ---------------------------------------------------------------- asosiy so'rov
    async def _req(self, method: str, path: str, *, params=None, data=None, retries: int = 3, token: str = None) -> dict:
        url = f"{self.base}/{path.lstrip('/')}"
        payload = dict(params or data or {})
        payload["access_token"] = token or self.token
        last = None
        for attempt in range(retries):
            try:
                kw = {"params": payload} if method == "GET" else {"data": payload}
                async with self.session.request(method, url, **kw) as r:
                    body = await r.json(content_type=None)
                    if r.status < 400 and "error" not in body:
                        return body
                    err = (body or {}).get("error", {})
                    log.error("IG API xato [%s %s] HTTP %s: %s", method, path, r.status, body)
                    msg = err.get("error_user_msg") or err.get("message") or f"HTTP {r.status}"
                    detail = f"{msg} (code={err.get('code')}, subcode={err.get('error_subcode')})"
                    last = IGError(detail, err.get("code"), r.status)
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

    # ---------------------------------------------------------------- DM (direct xabarlar)
    async def _page_ctx(self):
        """DM uchun (page_id, page_token). Instagram Login bo'lsa ("graph.instagram.com") 'me' ishlatiladi."""
        if self._page:
            return self._page
        if "graph.instagram.com" in self.cfg.graph_host:
            self._page = ("me", None)
            return self._page
        page_id = self.cfg.fb_page_id
        if not page_id:
            r = await self._req("GET", "me/accounts", params={"fields": "id,name,instagram_business_account", "limit": 50})
            for pg in r.get("data", []):
                if str((pg.get("instagram_business_account") or {}).get("id")) == str(self.account_id):
                    page_id = pg["id"]
                    break
        if not page_id:
            raise IGError("Instagramga ulangan Facebook Page topilmadi. Render'ga FACEBOOK_PAGE_ID qo'shing "
                          "va tokenga 'pages_show_list' ruxsatini bering.")
        tok = None
        try:
            r = await self._req("GET", page_id, params={"fields": "access_token"}, retries=1)
            tok = r.get("access_token")
        except IGError:
            pass
        self._page = (page_id, tok)
        return self._page

    async def dm_conversations(self, limit: int = 15) -> list:
        pid, tok = await self._page_ctx()
        r = await self._req("GET", f"{pid}/conversations", params={
            "platform": "instagram",
            "limit": limit,
            "fields": "updated_time,messages.limit(6){id,created_time,from,message}",
        }, token=tok)
        return r.get("data", [])

    async def dm_diagnose(self) -> list:
        """DM ulanishini bosqichma-bosqich tekshiradi. [(ok, matn), ...]"""
        out = []
        try:
            info = await self.account_info()
            out.append((True, f"Instagram akkaunt: @{info.get('username')}"))
        except Exception as e:
            out.append((False, f"Instagram akkaunt: {e}"))
            return out
        if "graph.instagram.com" in self.cfg.graph_host:
            out.append((True, "Rejim: Instagram Login (Page kerak emas)"))
        else:
            pid = self.cfg.fb_page_id or "(kiritilmagan, avtomatik qidiriladi)"
            try:
                self._page = None
                pid, tok = await self._page_ctx()
                out.append((True, f"Facebook Page: {pid}"))
                out.append((bool(tok), "Page tokeni olindi" if tok else
                            "Page tokeni olinmadi (System User tokeni to'g'ridan-to'g'ri ishlatiladi)"))
            except Exception as e:
                out.append((False, f"Facebook Page ({pid}): {e}"))
                return out
        try:
            convs = await self.dm_conversations(5)
            out.append((True, f"DM suhbatlar o'qildi: {len(convs)} ta"))
        except Exception as e:
            out.append((False, f"DM suhbatlarni o'qish: {e}"))
        return out

    async def send_dm(self, recipient_id: str, text: str) -> dict:
        pid, tok = await self._page_ctx()
        text = text.encode("utf-8")[:950].decode("utf-8", errors="ignore")
        data = {"recipient": json.dumps({"id": str(recipient_id)}), "message": json.dumps({"text": text})}
        if pid != "me":
            data["messaging_type"] = "RESPONSE"
        return await self._req("POST", f"{pid}/messages", data=data, token=tok)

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

        pub = None
        for i in range(4):  # Instagram ba'zan FINISHED dan keyin ham bir necha soniya "tayyor emas" deydi
            try:
                pub = await self._req("POST", f"{self.account_id}/media_publish", data={"creation_id": cid}, retries=1)
                break
            except IGError as e:
                if i == 3 or e.code not in (1, 2, 4, 9007):
                    raise
                await asyncio.sleep(10)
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

    async def dm_reply(self, st, history: list, user_text: str) -> str:
        system = self.system_prompt(
            st,
            "Instagram direct (DM) xabariga javob yozasan: 1-3 qisqa gap, tabiiy va insoniy, suhbat kontekstini hisobga ol. "
            "Narx, va'da yoki shaxsiy ma'lumot berma; bilmasang, egasi tez orada javob berishini ayt. "
            "Faqat javob matnini qaytar, tushuntirish yoki qo'shtirnoq qo'shma.",
        )
        merged = []
        for m in list(history) + [{"role": "user", "content": user_text}]:
            if merged and merged[-1]["role"] == m["role"]:
                merged[-1]["content"] += "\n" + m["content"]
            else:
                merged.append(dict(m))
        while merged and merged[0]["role"] != "user":
            merged.pop(0)
        text = await self._complete(system, merged, temperature=0.9, max_tokens=500)
        return text.strip().strip('"“”').strip()[:900]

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

cfg = load_config()
TZ = ZoneInfo(cfg.tz)
st = BotState(cfg)
bot: Bot = None
ig: InstagramClient = None
ai: AIService = None
http: aiohttp.ClientSession = None
EXTRAS = None  # extras.py moduli (main() ichida ulanadi)


# ============================================================ yordamchilar
def esc(t) -> str:
    return html.escape(str(t if t is not None else ""))


async def safe_edit(msg, text, **kw):
    """edit_text, lekin 'message is not modified' xatosini e'tiborsiz qoldiradi."""
    try:
        return await msg.edit_text(text, **kw)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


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
    dmtext = State()


class Reply(StatesGroup):
    manual = State()


# ============================================================ start / menyu
WELCOME = ("👋 <b>Instagram boshqaruv boti</b>\n\nPastdagi menyudan foydalaning yoki istalgan savolni yozing — AI javob beradi.\n"
           "Video yuborsangiz (yoki ochiq video havolasi), uni Catbox orqali MP4 havolaga aylantirib, Reels qilib joylashga tayyorlayman.")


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


async def media_totals(since: int, until: int) -> dict:
    """Akkaunt umumiy insights ishlamasa: oraliqdagi postlar statistikasini yig'ib hisoblaydi."""
    media = await ig.get_media(50)
    keep = []
    for x in media:
        ts = parse_ts(x.get("timestamp"))
        if ts and since <= ts.timestamp() < until:
            keep.append(x)
    sem = asyncio.Semaphore(4)

    async def one(x):
        async with sem:
            return await ig.media_insights(x["id"])

    res = await asyncio.gather(*[one(x) for x in keep], return_exceptions=True)
    tot = {k: 0 for k in ("reach", "views", "likes", "comments", "shares", "saves", "total_interactions")}
    for r in res:
        if isinstance(r, Exception):
            continue
        for src, dst in (("reach", "reach"), ("views", "views"), ("likes", "likes"), ("comments", "comments"),
                         ("shares", "shares"), ("saved", "saves"), ("total_interactions", "total_interactions")):
            tot[dst] += r.get(src) or 0
    out = {"profile_views": None, "accounts_engaged": None}
    out.update(tot)
    return out


async def build_stats(title: str, cur: tuple, prev: tuple, prev_label: str):
    c, p, info, fd = await asyncio.gather(
        ig.account_totals(*cur), ig.account_totals(*prev), ig.account_info(), ig.follower_delta(*cur), return_exceptions=True)
    if isinstance(info, Exception):
        raise info
    c, p, fd = _ok(c) or {}, _ok(p) or {}, _ok(fd)
    used_media = False
    if not any(v is not None for v in c.values()):  # umumiy insights yopiq (#10) -> postlar bo'yicha yig'indi
        try:
            c, p = await asyncio.gather(media_totals(*cur), media_totals(*prev))
            used_media = True
        except Exception as e:
            log.warning("media_totals xatosi: %s", e)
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
        if used_media:
            html_lines.append("<i>ℹ️ Raqamlar shu davrda joylangan postlar bo'yicha yig'indi (akkaunt umumiy statistikasi Meta tomonidan yopiq).</i>")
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
            hidden = False
            if EXTRAS is not None:
                try:
                    hidden = await EXTRAS.on_spam(c)
                except Exception as e:
                    log.warning("Izohni yashirib bo'lmadi: %s", e)
            await notify_comment(c, "\n⛔ <i>Taqiqlangan so'z bor — avto-javob berilmadi.</i>"
                                 + ("\n🙈 <i>Izoh Instagramda yashirildi.</i>" if hidden else ""))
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
            await safe_edit(cq.message, cq.message.html_text + f"\n\n✅ <b>Yuborildi:</b> {esc(text)}")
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
    await m.answer("🎬 Video faylni yuboring (20 MB gacha) yoki ochiq video havolasini (https://…mp4) yozing.\n"
                   "Bot videoni Catbox'ga yuklab, MP4 havola yaratadi.")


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
        status = await cq.message.answer("⏳ Video tayyorlanmoqda…")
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


async def _set_status(status, text: str):
    if status:
        try:
            await status.edit_text(text)
        except TelegramBadRequest:
            pass


async def get_video_bytes(src: dict) -> bytes:
    """Manbadan (Telegram fayli yoki havola) video baytlarini oladi."""
    if src["type"] == "file":
        try:
            buf = await bot.download(src["file_id"])
        except TelegramBadRequest as e:
            if "too big" in str(e).lower():
                raise IGError("Video 20 MB dan katta — Telegram bot uni yuklab ola olmaydi. "
                              "Videoni siqing yoki ochiq havola (https://…mp4) yuboring.")
            raise
        return buf.read()
    async with http.get(src["url"], timeout=aiohttp.ClientTimeout(total=600)) as r:
        if r.status != 200:
            raise IGError(f"Havoladan video olinmadi (HTTP {r.status})")
        data = await r.read()
    if len(data) < 1024:
        raise IGError("Havola video emas (juda kichik fayl).")
    return data


async def do_publish(item: dict, status: Message = None):
    try:
        src = item["source"]
        if src["type"] == "url" and DIRECT_MP4_RE.match(src["url"]):
            mp4_url = src["url"]  # allaqachon Catbox havolasi
        else:
            await _set_status(status, "⬇️ Video olinmoqda…")
            data = await get_video_bytes(src)
            await _set_status(status, f"☁️ Catbox'ga yuklanmoqda… ({len(data) / 1048576:.1f} MB)")
            mp4_url = await upload_to_catbox(http, data, cfg.catbox_userhash)
        await _set_status(status, f"📤 Instagramga yuborilmoqda…\n🔗 <code>{esc(mp4_url)}</code>\n(1-3 daqiqa olishi mumkin)")
        media_id = await ig.publish_reel(caption=item["caption"], video_url=mp4_url)
        link = await ig.permalink(media_id)
        text = f"✅ <b>Reels joylandi!</b>\n{esc(link)}\n\n🔗 MP4: <code>{esc(mp4_url)}</code>"
        if status:
            await status.edit_text(text)
        else:
            await notify_admins("🗓 Rejalashtirilgan video joylandi.\n" + text)
    except Exception as e:
        log.error("Publish xatosi: %s", e, exc_info=e)
        text = f"❌ <b>Joylanmadi</b>\n<code>{esc(friendly_err(e))[:900]}</code>"
        if status:
            await _set_status(status, text)
        else:
            await notify_admins("🗓 Rejalashtirilgan video joylanmadi.\n" + text)


# ============================================================ DM (direct xabarlar)
DM_MODES = {"off": "🚫 O'chiq", "ai": "🤖 AI javob", "fixed": "📌 Belgilangan javob"}


def _is_me(sender: dict) -> bool:
    return (str(sender.get("id")) == str(ig.account_id)
            or (sender.get("username") or "").lower() == (st.own_username or "x"))


async def handle_dm(msgs: list, last: dict, sender: dict):
    username = sender.get("username") or sender.get("id") or "?"
    text_in = (last.get("message") or "").strip() or "(rasm, video, story yoki post yuborildi)"
    try:
        if st.dm_mode == "fixed":
            if not st.dm_fixed:
                raise IGError("Belgilangan javob matni kiritilmagan (Sozlamalar → DM).")
            reply = st.dm_fixed.replace("{username}", str(username))
        else:
            hist = [{"role": "assistant" if _is_me(m.get("from") or {}) else "user",
                     "content": (m.get("message") or "(media)")} for m in msgs[:-1][-5:]]
            reply = await ai.dm_reply(st, hist, text_in)
            st.recent_replies.append(reply)
        await ig.send_dm(sender["id"], reply)
        await notify_admins(f"📩 <b>DM javobi</b> → @{esc(username)}\n«{esc(text_in)[:300]}»\n↪️ {esc(reply)[:600]}")
    except Exception as e:
        await notify_admins(f"⚠️ DM javob yuborilmadi (@{esc(username)}):\n<code>{esc(friendly_err(e))[:500]}</code>")


async def check_dms() -> int:
    if st.own_username is None:
        st.own_username = ((await ig.account_info()).get("username") or "").lower()
    convs = await ig.dm_conversations(15)
    now = datetime.now(timezone.utc)
    # birinchi skanerda faqat oxirgi 10 daqiqadagi xabarlarga javob beramiz (eski chatlarga yozib yubormaslik uchun)
    cutoff = now - (timedelta(hours=23) if st.dm_primed else timedelta(minutes=10))
    handled = 0
    for conv in convs:
        msgs = (conv.get("messages") or {}).get("data") or []
        if not msgs:
            continue
        msgs.sort(key=lambda m: m.get("created_time") or "")
        last = msgs[-1]
        mid = last.get("id")
        if not mid or mid in st.dm_seen:
            continue
        st.mark_dm_seen(mid)
        sender = last.get("from") or {}
        if _is_me(sender) or not sender.get("id"):
            continue
        ts = parse_ts(last.get("created_time"))
        if ts and ts < cutoff:
            continue
        await handle_dm(msgs, last, sender)
        handled += 1
        await asyncio.sleep(3)
    st.dm_primed = True
    return handled


async def dm_loop():
    await asyncio.sleep(20)
    while True:
        try:
            if st.dm_mode != "off":
                await check_dms()
                st.dm_err = False
        except Exception as e:
            log.error("DM tekshirish xatosi: %s", e)
            if not st.dm_err:  # bir xil xato haqida faqat bir marta xabar beramiz
                st.dm_err = True
                await notify_admins("⚠️ <b>DM tekshirish xatosi</b>:\n<code>" + esc(friendly_err(e))[:600] + "</code>\n"
                                    "Tokenda <i>instagram_manage_messages</i> va <i>pages_manage_metadata</i> ruxsati bo'lishi kerak; "
                                    "Instagram ilovasida «Xabarlarga ruxsat» (connected tools) yoqilgan bo'lsin.")
        await asyncio.sleep(cfg.dm_poll_interval)


def dm_menu():
    fixed = esc(st.dm_fixed) if st.dm_fixed else "<i>(kiritilmagan)</i>"
    text = (f"📩 <b>DM (direct xabarlar)</b>\n\nRejim: <b>{DM_MODES[st.dm_mode]}</b>\n\n"
            f"📌 Belgilangan javob:\n{fixed}\n\n"
            "<i>Story javoblari, story/post yuborishlar ham DM bo'lib keladi — ularga ham shu rejim ishlaydi. "
            "Matnda <code>{username}</code> yozsangiz, o'rniga foydalanuvchi nomi qo'yiladi.</i>")
    kb = ikb([
        [("🚫 O'chiq", "dm:off"), ("🤖 AI javob", "dm:ai")],
        [("📌 Belgilangan javob", "dm:fixed")],
        [("✏️ Javob matnini yozish", "dm:text")],
        [("🔍 Hozir tekshirish", "dm:now"), ("⬅️ Orqaga", "dm:back")],
    ])
    return text, kb


@admin.callback_query(F.data.startswith("dm:"))
async def cb_dm(cq: CallbackQuery, state: FSMContext):
    action = cq.data.split(":")[1]
    if action in ("off", "ai", "fixed"):
        st.dm_mode = action
        st.dm_primed = False
        st.dm_err = False
        if action == "fixed" and not st.dm_fixed:
            await state.set_state(Cfg.dmtext)
            await cq.message.answer("✏️ Belgilangan javob matnini yozing (bekor qilish: /cancel):")
        text, kb = dm_menu()
        await safe_edit(cq.message, text, reply_markup=kb)
        return await cq.answer("Saqlandi")
    if action == "text":
        await state.set_state(Cfg.dmtext)
        await cq.message.answer("✏️ Belgilangan javob matnini yozing (bekor qilish: /cancel):")
        return await cq.answer()
    if action == "now":
        await cq.answer("Tekshirilmoqda…")
        try:
            lines = await ig.dm_diagnose()
        except Exception as e:
            return await cq.message.answer(f"❌ <code>{esc(friendly_err(e))}</code>")
        report = "\n".join(("✅ " if ok else "❌ ") + esc(t) for ok, t in lines)
        all_ok = all(ok for ok, _ in lines[:1]) and not any(
            (not ok) and ("Page tokeni" not in t) for ok, t in lines)
        extra = ""
        if all_ok and st.dm_mode != "off":
            try:
                n = await check_dms()
                extra = f"\n\n📨 Javob berilgan DM: <b>{n}</b>"
            except Exception as e:
                extra = f"\n\n❌ <code>{esc(friendly_err(e))}</code>"
        elif all_ok:
            extra = "\n\nℹ️ DM rejimi o'chiq: javoblar yuborilmaydi. «AI javob» yoki «Belgilangan javob» ni yoqing."
        return await cq.message.answer("🔍 <b>DM ulanish tekshiruvi</b>\n\n" + report + extra)
    if action == "back":
        text, kb = settings_view()
        await safe_edit(cq.message, text, reply_markup=kb)
        return await cq.answer()


@admin.message(Cfg.dmtext, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def set_dmtext(m: Message, state: FSMContext):
    st.dm_fixed = m.text.strip()[:900]
    await state.clear()
    await m.answer("✅ Belgilangan javob saqlandi:\n" + esc(st.dm_fixed), reply_markup=MAIN_MENU)


# ============================================================ navbat
async def scheduler_loop():
    await asyncio.sleep(15)
    while True:
        try:
            now = datetime.now(timezone.utc)
            for item in [q for q in st.queue if q["run_at"] <= now]:
                st.queue.remove(item)
                await do_publish(item)
        except Exception as e:
            await report_error("rejalashtirish", e)
        await asyncio.sleep(20)


@admin.message(F.text == BTN_QUEUE)
async def btn_queue(m: Message, state: FSMContext):
    await state.clear()
    if not st.queue:
        return await m.answer("🗓 Navbat bo'sh.")
    for q in sorted(st.queue, key=lambda x: x["run_at"]):
        when = q["run_at"].astimezone(TZ).strftime("%d.%m.%Y %H:%M")
        cap = (q["caption"] or "(captionsiz)")[:150]
        await m.answer(f"🗓 #{q['id']} — <b>{when}</b>\n{esc(cap)}",
                       reply_markup=ikb([[("🗑 Bekor qilish", f"qd:{q['id']}")]]))


@admin.callback_query(F.data.startswith("qd:"))
async def cb_queue_delete(cq: CallbackQuery):
    qid = int(cq.data.split(":")[1])
    before = len(st.queue)
    st.queue = [q for q in st.queue if q["id"] != qid]
    await cq.message.edit_reply_markup(reply_markup=None)
    await cq.answer("Bekor qilindi" if len(st.queue) < before else "Topilmadi")


# ============================================================ sozlamalar
def settings_view():
    text = (
        "⚙️ <b>Sozlamalar</b>\n\n"
        f"🤖 Avto-javob: <b>{'YOQILGAN ✅' if st.auto_reply else 'O‘CHIQ ⛔'}</b>\n"
        f"🎨 Uslub: <b>{esc(STYLES[st.style][0])}</b>\n"
        f"🌐 Til: <b>{esc(st.language)}</b>\n"
        f"⛔ Stop-so'zlar: {esc(', '.join(sorted(st.stop_words)) or '—')}\n"
        f"📩 DM javob: <b>{DM_MODES[st.dm_mode]}</b>\n"
        f"⏱ Izoh tekshiruvi: har {cfg.poll_interval} soniyada"
    )
    kb = ikb([
        [(f"🤖 Avto-javobni {'o‘chirish' if st.auto_reply else 'yoqish'}", "cf:auto")],
        [("🎨 Uslub", "cf:style"), ("🌐 Til", "cf:lang")],
        [("⛔ Stop-so'zlar", "cf:stop"), ("📩 DM", "cf:dm")],
        [("🔌 Ulanishni tekshirish", "cf:check")],
    ])
    return text, kb


@admin.message(F.text == BTN_SET)
async def btn_settings(m: Message, state: FSMContext):
    await state.clear()
    text, kb = settings_view()
    await m.answer(text, reply_markup=kb)


@admin.callback_query(F.data.startswith("cf:"))
async def cb_settings(cq: CallbackQuery, state: FSMContext):
    action = cq.data.split(":")[1]
    if action == "auto":
        st.auto_reply = not st.auto_reply
        text, kb = settings_view()
        await safe_edit(cq.message, text, reply_markup=kb)
        return await cq.answer("Avto-javob " + ("yoqildi" if st.auto_reply else "o'chirildi"))
    if action == "style":
        rows = [[(name, f"cs:{key}")] for key, (name, _) in STYLES.items()]
        await safe_edit(cq.message, "🎨 Javob uslubini tanlang:", reply_markup=ikb(rows))
        return await cq.answer()
    if action == "lang":
        rows = [[("🇺🇿 O'zbekcha", "cl:uz"), ("🇷🇺 Русский", "cl:ru")], [("🇬🇧 English", "cl:en"), ("🌐 Avto", "cl:auto")]]
        await safe_edit(cq.message, "🌐 Javob tilini tanlang:", reply_markup=ikb(rows))
        return await cq.answer()
    if action == "stop":
        await state.set_state(Cfg.stopwords)
        await cq.message.answer("⛔ Stop-so'zlarni vergul bilan yozing (masalan: <code>spam, reklama, link</code>).\n"
                                "Tozalash uchun <code>-</code> yuboring.")
        return await cq.answer()
    if action == "dm":
        text, kb = dm_menu()
        await safe_edit(cq.message, text, reply_markup=kb)
        return await cq.answer()
    if action == "check":
        await cq.answer("Tekshirilmoqda…")
        await cq.message.answer(await connection_report())


@admin.callback_query(F.data.startswith("cs:"))
async def cb_style(cq: CallbackQuery, state: FSMContext):
    key = cq.data.split(":")[1]
    if key not in STYLES:
        return await cq.answer()
    st.style = key
    if key == "custom":
        await state.set_state(Cfg.prompt)
        await cq.message.answer("✍️ Maxsus uslub ko'rsatmasini yozing (masalan: «Yosh, hazilkash, qisqa gapir»):")
        return await cq.answer()
    text, kb = settings_view()
    await safe_edit(cq.message, text, reply_markup=kb)
    await cq.answer("Saqlandi")


@admin.callback_query(F.data.startswith("cl:"))
async def cb_lang(cq: CallbackQuery):
    code = cq.data.split(":")[1]
    if code in ("uz", "ru", "en", "auto"):
        st.language = code
    text, kb = settings_view()
    await safe_edit(cq.message, text, reply_markup=kb)
    await cq.answer("Saqlandi")


@admin.message(Cfg.prompt, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def set_prompt(m: Message, state: FSMContext):
    st.custom_prompt = m.text.strip()[:1000]
    st.style = "custom"
    await state.clear()
    await m.answer("✅ Maxsus uslub saqlandi.", reply_markup=MAIN_MENU)


@admin.message(Cfg.stopwords, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def set_stopwords(m: Message, state: FSMContext):
    raw = m.text.strip()
    st.stop_words = set() if raw == "-" else {w.strip().lower() for w in raw.split(",") if w.strip()}
    await state.clear()
    await m.answer("✅ Stop-so'zlar: " + (esc(", ".join(sorted(st.stop_words))) or "bo'sh"), reply_markup=MAIN_MENU)


@admin.message(F.text == BTN_CLEAR)
async def btn_clear(m: Message, state: FSMContext):
    await state.clear()
    st.history.pop(m.from_user.id, None)
    await m.answer("🧹 Suhbat tozalandi.", reply_markup=MAIN_MENU)


# ============================================================ AI suhbat
@chat.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def ai_chat(m: Message):
    uid = m.from_user.id
    if uid not in cfg.admin_ids and not cfg.public_ai:
        return
    hist = st.history.setdefault(uid, deque(maxlen=12))
    await bot.send_chat_action(m.chat.id, "typing")
    try:
        answer = await ai.chat(st, list(hist), m.text)
    except Exception as e:
        return await m.answer(f"❌ <code>{esc(friendly_err(e))}</code>")
    hist.append({"role": "user", "content": m.text})
    hist.append({"role": "assistant", "content": answer})
    await m.answer(esc(answer)[:4000])


async def on_error(event: ErrorEvent):
    await report_error("bot", event.exception)


# ============================================================ health server + main
async def health(_request):
    return web.json_response({"status": "ok", "bot": "instaai", "queue": len(st.queue)})


async def main():
    global bot, ig, ai, http, EXTRAS
    http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
    bot = Bot(cfg.telegram_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    ig = InstagramClient(cfg, http)
    ai = AIService(cfg, http)

    dp = Dispatcher(storage=MemoryStorage())
    try:  # qo'shimcha funksiyalar (extras.py): xato bo'lsa ham asosiy bot ishlayveradi
        import extras
        extras.setup(sys.modules[__name__], dp)
        EXTRAS = extras
    except Exception as e:
        log.error("extras.py ulanmadi: %s", e, exc_info=e)
    dp.include_router(admin)
    dp.include_router(chat)
    dp.errors.register(on_error)

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", cfg.port).start()
    log.info("Health server: port %s", cfg.port)

    tasks = [asyncio.create_task(comments_loop()), asyncio.create_task(scheduler_loop()), asyncio.create_task(dm_loop())]
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for t in tasks:
            t.cancel()
        await runner.cleanup()
        await http.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
