"""Мой Телеграм — веб-версия (локальный сервер + страница для браузера).

Запуск:  python web_telegram.py        (откроется http://127.0.0.1:8765)
Демо без входа в аккаунт:  python web_telegram.py --demo

Сервер слушает только 127.0.0.1, то есть доступен лишь на этом компьютере.
Данные входа хранятся рядом: config.json (api_id/api_hash), my_telegram.session
(вход в аккаунт — никому не отправляйте!), папка cache.
"""
import argparse
import asyncio
import io
import json
import mimetypes
import re
import secrets
import sys
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote, urlparse

from aiohttp import WSMsgType, web

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
SESSION = str(BASE / "my_telegram")
CACHE = BASE / "cache"
for sub in ("avatars", "media", "tmp", "uploads"):
    (CACHE / sub).mkdir(parents=True, exist_ok=True)

mimetypes.add_type("audio/ogg", ".oga")
mimetypes.add_type("audio/ogg", ".opus")
mimetypes.add_type("image/webp", ".webp")


class ApiError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# ---------------------------------------------------------------- Telegram
class Tg:
    def __init__(self):
        self.client = None
        self.stage = "phone"          # phone | code | password
        self.phone = None
        self.me_name = ""
        self.me_id = 0
        self.entities = {}
        self.sockets = set()
        self.locks = {}
        self.attached = False

    # --- подключение и вход
    async def _telethon(self):
        global TelegramClient, events, utils, tl, errors
        from telethon import TelegramClient, events, utils, errors
        from telethon.tl import types as tl
        return True

    async def configure(self, api_id, api_hash):
        await self._telethon()
        try:
            api_id = int(api_id)
        except (TypeError, ValueError):
            raise ApiError("api_id должен быть числом")
        if not api_hash or len(api_hash.strip()) < 16:
            raise ApiError("api_hash выглядит неправильно")
        self.client = TelegramClient(SESSION, api_id, api_hash.strip())
        await self.client.connect()
        CONFIG.write_text(json.dumps({"api_id": api_id,
                                      "api_hash": api_hash.strip()}),
                          encoding="utf-8")
        self.stage = "phone"

    async def _connect_saved(self):
        await self._telethon()
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        self.client = TelegramClient(SESSION, int(cfg["api_id"]), cfg["api_hash"])
        await self.client.connect()

    async def state(self):
        if self.client is None and CONFIG.exists():
            await self._connect_saved()
        if self.client is None:
            return {"stage": "config"}
        if await self.client.is_user_authorized():
            await self._ready()
            return {"stage": "ready", "me": self.me_name, "me_id": self.me_id}
        return {"stage": self.stage}

    async def send_phone(self, phone):
        if self.client is None:
            raise ApiError("Сначала введите api_id и api_hash")
        phone = (phone or "").strip().replace(" ", "")
        if not phone:
            raise ApiError("Введите номер телефона")
        try:
            await self.client.send_code_request(phone)
        except errors.ApiIdInvalidError:
            await self.client.disconnect()
            self.client = None
            CONFIG.unlink(missing_ok=True)
            raise ApiError("Неверные api_id/api_hash. Введите их заново.")
        except errors.PhoneNumberInvalidError:
            raise ApiError("Неверный номер телефона")
        self.phone = phone
        self.stage = "code"

    async def send_code(self, code):
        try:
            await self.client.sign_in(self.phone, (code or "").strip())
        except errors.SessionPasswordNeededError:
            self.stage = "password"
            return
        except errors.PhoneCodeInvalidError:
            raise ApiError("Неверный код")
        except errors.PhoneCodeExpiredError:
            self.stage = "phone"
            raise ApiError("Код устарел. Запросите новый.")
        await self._ready()

    async def send_password(self, pwd):
        try:
            await self.client.sign_in(password=pwd or "")
        except errors.PasswordHashInvalidError:
            raise ApiError("Неверный пароль")
        await self._ready()

    async def _ready(self):
        if self.attached:
            return
        me = await self.client.get_me()
        self.me_id = me.id
        self.me_name = utils.get_display_name(me)
        c = self.client
        c.add_event_handler(self._on_new, events.NewMessage())
        c.add_event_handler(self._on_edit, events.MessageEdited())
        c.add_event_handler(self._on_del, events.MessageDeleted())
        self.attached = True

    # --- события
    async def broadcast(self, payload):
        for ws in list(self.sockets):
            try:
                await ws.send_json(payload)
            except Exception:  # noqa: BLE001
                self.sockets.discard(ws)

    async def _on_new(self, ev):
        m = self.conv(ev.message, await ev.get_sender())
        m["chat"] = ev.chat_id or m["chat"]
        await self.broadcast({"t": "new", "m": m})

    async def _on_edit(self, ev):
        m = self.conv(ev.message, await ev.get_sender())
        m["chat"] = ev.chat_id or m["chat"]
        await self.broadcast({"t": "edit", "m": m})

    async def _on_del(self, ev):
        await self.broadcast({"t": "del", "chat": ev.chat_id,
                              "ids": list(ev.deleted_ids)})

    # --- преобразование
    @staticmethod
    def paid_items(m):
        md = getattr(m, "media", None)
        if isinstance(md, tl.MessageMediaPaidMedia):
            return md, [e.media for e in md.extended_media
                        if isinstance(e, tl.MessageExtendedMedia)]
        return None, []

    def classify(self, m):
        if m.action:
            return "service"
        pm, items = self.paid_items(m)
        if pm is not None:
            if items and isinstance(items[0], tl.MessageMediaPhoto):
                return "photo"
            return "file" if items else "paid"
        if m.photo:
            return "photo"
        if m.voice:
            return "voice"
        if m.video_note:
            return "videonote"
        if m.sticker:
            return "sticker"
        if m.gif:
            return "gif"
        if m.video:
            return "video"
        if m.audio:
            return "audio"
        if m.document:
            return "file"
        if m.media and not m.web_preview:
            return "media"
        return "text"

    def conv(self, m, sender=None):
        sender = sender or m.sender
        pm, _items = self.paid_items(m)
        f = m.file
        return {
            "id": m.id, "chat": m.chat_id, "out": bool(m.out),
            "text": m.raw_text or "", "date": int(m.date.timestamp()),
            "sender": "Вы" if m.out else (utils.get_display_name(sender) if sender else ""),
            "kind": self.classify(m),
            "fname": (f.name or "") if f else "",
            "fsize": (f.size or 0) if f else 0,
            "duration": (f.duration or 0) if f else 0,
            "mime": (f.mime_type or "") if f else "",
            "emoji": getattr(f, "emoji", "") if f else "",
            "reply": m.reply_to_msg_id,
            "edited": bool(m.edit_date),
            "paid": pm is not None,
            "stars": pm.stars_amount if pm is not None else 0,
        }

    @staticmethod
    def preview(m):
        if m is None:
            return ""
        text = (m.raw_text or "").replace("\n", " ")
        if m.action:
            return "Служебное сообщение"
        if m.photo:
            return ("🖼 Фото " + text).strip()
        if m.voice:
            return "🎤 Голосовое"
        if m.video or m.video_note or m.gif:
            return ("🎬 Видео " + text).strip()
        if m.sticker:
            return "🙂 Стикер"
        if m.document:
            return "📎 " + ((m.file.name if m.file and m.file.name else "Файл"))
        if m.media and not m.web_preview:
            return ("📎 Вложение " + text).strip()
        return text

    @staticmethod
    def status_of(entity):
        if isinstance(entity, tl.User):
            if entity.bot:
                return "бот"
            st = entity.status
            if isinstance(st, tl.UserStatusOnline):
                return "в сети"
            if isinstance(st, tl.UserStatusOffline):
                return "был(а) " + st.was_online.astimezone().strftime("%d.%m в %H:%M")
            if isinstance(st, tl.UserStatusRecently):
                return "был(а) недавно"
            if isinstance(st, tl.UserStatusLastWeek):
                return "был(а) на этой неделе"
            if isinstance(st, tl.UserStatusLastMonth):
                return "был(а) в этом месяце"
            return "был(а) давно"
        if isinstance(entity, tl.Channel):
            return "группа" if entity.megagroup else "канал"
        return "группа"

    # --- операции
    async def dialogs(self):
        out = []
        async for d in self.client.iter_dialogs(limit=200):
            e = d.entity
            self.entities[d.id] = e
            name = "Избранное" if getattr(e, "id", 0) == self.me_id else (d.name or "Без имени")
            out.append({
                "id": d.id, "name": name, "unread": d.unread_count,
                "pinned": bool(d.pinned), "is_user": d.is_user,
                "is_group": d.is_group, "is_channel": d.is_channel,
                "is_bot": isinstance(e, tl.User) and bool(e.bot),
                "is_contact": isinstance(e, tl.User) and bool(e.contact),
                "preview": self.preview(d.message),
                "date": int(d.date.timestamp()) if d.date else 0,
                "subtitle": self.status_of(e)})
        return out

    async def entity(self, chat):
        if chat not in self.entities:
            await self.dialogs()
        if chat not in self.entities:
            raise ApiError("Чат не найден", 404)
        return self.entities[chat]

    async def history(self, chat, limit=50, offset_id=0):
        ent = await self.entity(chat)
        msgs = await self.client.get_messages(ent, limit=limit, offset_id=offset_id)
        return [self.conv(m) for m in reversed(msgs)]

    async def send(self, chat, text, reply_to, edit_id, files):
        ent = await self.entity(chat)
        c = self.client
        if edit_id:
            m = await c.edit_message(ent, edit_id, text)
            return [self.conv(m)]
        out = []
        if files:
            exts = {Path(f).suffix.lower() for f in files}
            images = exts <= {".jpg", ".jpeg", ".png", ".webp"}
            if len(files) > 1 and images:
                res = await c.send_file(ent, files, caption=text or None,
                                        reply_to=reply_to)
                out += res if isinstance(res, list) else [res]
            else:
                for i, f in enumerate(files):
                    out.append(await c.send_file(
                        ent, f, caption=(text or None) if i == 0 else None,
                        reply_to=reply_to if i == 0 else None))
        else:
            parts = [text[i:i + 4000] for i in range(0, len(text), 4000)]
            for i, part in enumerate(parts):
                out.append(await c.send_message(
                    ent, part, reply_to=reply_to if i == 0 else None))
        return [self.conv(m) for m in out]

    async def delete(self, chat, ids):
        ent = await self.entity(chat)
        await self.client.delete_messages(ent, ids)
        await self.broadcast({"t": "del", "chat": chat, "ids": ids})

    async def read(self, chat):
        ent = await self.entity(chat)
        await self.client.send_read_acknowledge(ent)

    async def avatar(self, chat):
        p = CACHE / "avatars" / f"{chat}.jpg"
        if p.exists():
            return p
        ent = await self.entity(chat)
        r = await self.client.download_profile_photo(ent, file=str(p), download_big=False)
        return p if r else None

    async def _message(self, chat, mid):
        ent = await self.entity(chat)
        m = await self.client.get_messages(ent, ids=mid)
        if not m:
            raise ApiError("Сообщение не найдено", 404)
        return m

    async def thumb(self, chat, mid):
        m = await self._message(chat, mid)
        pm, _ = self.paid_items(m)
        if pm is not None:
            for e in pm.extended_media:
                if isinstance(e, tl.MessageExtendedMediaPreview):
                    th = e.thumb
                    if isinstance(th, tl.PhotoStrippedSize):
                        return utils.stripped_photo_to_jpg(th.bytes)
                    if isinstance(th, tl.PhotoCachedSize):
                        return th.bytes
        raise ApiError("Нет превью", 404)

    async def media(self, chat, mid):
        key = f"{chat}_{mid}"
        found = [p for p in (CACHE / "media").glob(key + ".*")]
        if found:
            return found[0]
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            found = [p for p in (CACHE / "media").glob(key + ".*")]
            if found:
                return found[0]
            m = await self._message(chat, mid)
            pm, items = self.paid_items(m)
            target = m
            if pm is not None:
                if not items:
                    raise ApiError(
                        f"Это медиа закрыто: платное, ⭐ {pm.stars_amount}. Telegram "
                        "отдаёт оригинал только после оплаты. Владельцу канала оно "
                        "обычно доступно — проверьте, что вы вошли в аккаунт владельца.",
                        403)
                target = items[0]
            res = await self.client.download_media(target, file=str(CACHE / "tmp" / key))
            if not res:
                raise ApiError("Не удалось скачать файл", 404)
            res = Path(res)
            final = CACHE / "media" / res.name
            res.replace(final)
            return final


# ---------------------------------------------------------------- демо
class Demo(Tg):
    """Тестовые данные без входа в Telegram (для проверки интерфейса)."""

    def __init__(self):
        super().__init__()
        from PIL import Image, ImageDraw
        self.stage = "ready"
        self.me_name = "Демо"
        now = int(time.time())
        d = CACHE / "demo"
        d.mkdir(exist_ok=True)

        def pic(name, size, c1, c2, label):
            im = Image.new("RGB", size, c1)
            dr = ImageDraw.Draw(im)
            for y in range(size[1]):
                t = y / size[1]
                col = tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3))
                dr.line([(0, y), (size[0], y)], fill=col)
            dr.ellipse([size[0] * .3, size[1] * .25, size[0] * .7, size[1] * .75],
                       outline=(255, 255, 255), width=6)
            dr.text((20, 20), label, fill=(255, 255, 255))
            p = d / name
            im.save(p, quality=90)
            return p

        self.files = {
            10: pic("photo.jpg", (900, 600), (40, 90, 160), (230, 140, 80), "Фото"),
            11: pic("paid.jpg", (900, 600), (160, 60, 90), (240, 200, 80), "Платное фото"),
        }
        tiny = Image.new("RGB", (40, 27), (150, 70, 110))
        ImageDraw.Draw(tiny).ellipse([10, 5, 30, 22], fill=(240, 200, 120))
        bio = io.BytesIO()
        tiny.save(bio, "JPEG")
        self.tiny = bio.getvalue()
        doc = d / "Отчёт_Q4.txt"
        doc.write_text("демо-файл\n", encoding="utf-8")
        self.files[12] = doc

        def mk(i, chat, out, text, minutes, **kw):
            m = {"id": i, "chat": chat, "out": out, "text": text,
                 "date": now - minutes * 60, "sender": "Вы" if out else kw.pop("sender", "Анна"),
                 "kind": "text", "fname": "", "fsize": 0, "duration": 0, "mime": "",
                 "emoji": "", "reply": None, "edited": False, "paid": False, "stars": 0}
            m.update(kw)
            return m
        self.msgs = {
            3: [mk(1, 3, False, "Всем привет! Созвон в 15:00, ссылка: https://meet.example.com/abc", 190),
                mk(2, 3, True, "Отлично, буду 🙂", 185),
                mk(3, 3, False, "Нужно обсудить макеты и сроки. Это длинное сообщение, чтобы проверить перенос строк и ширину пузыря в окне чата.", 120, sender="Борис"),
                mk(4, 3, True, "Согласен", 118, reply=3, edited=True),
                mk(10, 3, False, "Фото с места", 60, kind="photo"),
                mk(12, 3, False, "", 50, kind="file", fname="Отчёт_Q4.txt", fsize=2400000),
                mk(11, 3, False, "Платное фото из канала", 40, kind="photo", paid=True, stars=50),
                mk(13, 3, False, "", 30, kind="paid", paid=True, stars=75)],
            2: [mk(20, 2, False, "Привет! Как дела?", 300, sender="Алишер Каримов")],
            1: [mk(30, 1, True, "заметка себе", 900)],
            4: [mk(40, 4, False, "Не забудь позвонить", 1500, sender="Мама")],
        }
        # (id, имя, непрочитанных, закреплён, тип: user|contact|group|channel|bot)
        self.info = [
            (1, "Избранное", 0, True, "user"), (2, "Алишер Каримов", 3, False, "contact"),
            (3, "Команда проекта", 12, False, "group"), (4, "Мама", 0, False, "contact"),
            (5, "Telegram", 0, False, "user"), (6, "Новости канала", 5, False, "channel"),
            (7, "Погодный бот", 0, False, "bot"), (8, "Незнакомец", 1, False, "user")]
        self.msgs[6] = [mk(60, 6, False, "Свежая новость дня", 200, sender="Новости канала")]
        self.msgs[7] = [mk(70, 7, False, "Сегодня +5, облачно", 400, sender="Погодный бот")]
        self.msgs[8] = [mk(80, 8, False, "Здравствуйте!", 500, sender="Незнакомец")]
        self.next_id = 100

    async def state(self):
        return {"stage": "ready", "me": self.me_name, "me_id": 1}

    async def dialogs(self):
        out = []
        for cid, name, unread, pinned, kind in self.info:
            ms = self.msgs.get(cid, [])
            last = ms[-1] if ms else None
            group = kind == "group"
            out.append({"id": cid, "name": name, "unread": unread, "pinned": pinned,
                        "is_user": kind in ("user", "contact", "bot"),
                        "is_group": group, "is_channel": kind == "channel",
                        "is_bot": kind == "bot", "is_contact": kind == "contact",
                        "preview": (last["text"] or "📎 Вложение") if last else "",
                        "date": last["date"] if last else 0,
                        "subtitle": {"group": "группа", "channel": "канал", "bot": "бот"}.get(kind, "в сети")})
        return out

    async def history(self, chat, limit=50, offset_id=0):
        ms = [m for m in self.msgs.get(chat, []) if not offset_id or m["id"] < offset_id]
        return ms[-limit:]

    async def send(self, chat, text, reply_to, edit_id, files):
        if edit_id:
            for m in self.msgs.get(chat, []):
                if m["id"] == edit_id:
                    m["text"], m["edited"] = text, True
                    return [m]
            return []
        self.next_id += 1
        kind = "photo" if files and Path(files[0]).suffix.lower() in (".png", ".jpg", ".jpeg") else ("file" if files else "text")
        m = {"id": self.next_id, "chat": chat, "out": True, "text": text,
             "date": int(time.time()), "sender": "Вы", "kind": kind,
             "fname": Path(files[0]).name if files else "", "fsize": 1234,
             "duration": 0, "mime": "", "emoji": "", "reply": reply_to,
             "edited": False, "paid": False, "stars": 0}
        if kind == "photo":
            self.files[m["id"]] = Path(files[0])
        self.msgs.setdefault(chat, []).append(m)
        return [m]

    async def delete(self, chat, ids):
        self.msgs[chat] = [m for m in self.msgs.get(chat, []) if m["id"] not in ids]
        await self.broadcast({"t": "del", "chat": chat, "ids": ids})

    async def read(self, chat):
        pass

    async def avatar(self, chat):
        return None

    async def thumb(self, chat, mid):
        return self.tiny

    async def media(self, chat, mid):
        if mid == 13:
            raise ApiError("Это медиа закрыто: платное, ⭐ 75. Telegram отдаёт "
                           "оригинал только после оплаты.", 403)
        if mid in self.files:
            return self.files[mid]
        raise ApiError("Нет файла", 404)

    async def incoming_later(self):
        await asyncio.sleep(6)
        self.next_id += 1
        m = {"id": self.next_id, "chat": 2, "out": False,
             "text": "Это новое сообщение пришло в реальном времени ⚡",
             "date": int(time.time()), "sender": "Алишер Каримов", "kind": "text",
             "fname": "", "fsize": 0, "duration": 0, "mime": "", "emoji": "",
             "reply": None, "edited": False, "paid": False, "stars": 0}
        self.msgs[2].append(m)
        await self.broadcast({"t": "new", "m": m})


# ---------------------------------------------------------------- HTTP
TOKEN_FILE = BASE / "access_token.txt"


def load_token() -> str:
    if TOKEN_FILE.exists():
        t = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if t:
            return t
    t = secrets.token_urlsafe(18)
    TOKEN_FILE.write_text(t, encoding="utf-8")
    return t


def norm_origin(o: str) -> str:
    o = o.strip().rstrip("/")
    p = urlparse(o)
    return f"{p.scheme}://{p.netloc}".lower() if p.scheme and p.netloc else ""


def load_origins(extra) -> set:
    found = set(extra or [])
    f = BASE / "origin.txt"
    if f.exists():
        found |= {ln.strip() for ln in f.read_text(encoding="utf-8").splitlines()
                  if ln.strip() and not ln.strip().startswith("#")}
    return {x for x in map(norm_origin, found) if x}


def cors_headers(origin: str) -> dict:
    return {"Access-Control-Allow-Origin": origin, "Vary": "Origin",
            "Access-Control-Allow-Private-Network": "true",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Max-Age": "600"}


@web.middleware
async def guard(req, handler):
    """Своя страница с этого компьютера пускается без кода. Страница с другого
    адреса (например GitHub Pages) — только если адрес разрешён и есть код доступа."""
    host = req.headers.get("Host", "")
    if host.rsplit(":", 1)[0].strip("[]") not in ("127.0.0.1", "localhost", "::1"):
        return web.Response(status=403, text="forbidden")
    origin = req.headers.get("Origin")
    same = not origin or urlparse(origin).netloc == host
    remote = (not same) or req.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none")
    cors = None
    if remote:
        src = norm_origin(origin or "") or norm_origin(req.headers.get("Referer", ""))
        if src and src not in req.app["origins"]:
            return web.Response(status=403, text="origin not allowed")
        if req.method == "OPTIONS" and src:
            return web.Response(status=204, headers=cors_headers(src))
        if not secrets.compare_digest(req.query.get("token", ""), req.app["token"]):
            hdr = cors_headers(src) if src else {}
            return web.json_response({"error": "Неверный код доступа"}, status=403, headers=hdr)
        cors = src or None
    try:
        resp = await handler(req)
    except ApiError as e:
        resp = web.json_response({"error": str(e)}, status=e.status)
    except web.HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        resp = web.json_response({"error": str(e) or e.__class__.__name__}, status=500)
    if cors and not isinstance(resp, web.WebSocketResponse):
        resp.headers.update(cors_headers(cors))
    return resp


def tg_of(req) -> Tg:
    return req.app["tg"]


def qint(req, name, default=None):
    v = req.query.get(name)
    if v is None:
        if default is None:
            raise ApiError(f"Нет параметра {name}")
        return default
    try:
        return int(v)
    except ValueError:
        raise ApiError(f"Неверный параметр {name}")


async def h_index(req):
    for p in (BASE / "index.html", BASE / "web" / "index.html"):
        if p.exists():
            return web.FileResponse(p, headers={"Cache-Control": "no-store"})
    return web.Response(status=500, text="Не найден index.html рядом с web_telegram.py")


async def h_state(req):
    return web.json_response(await tg_of(req).state())


async def h_config(req):
    b = await req.json()
    await tg_of(req).configure(b.get("api_id"), b.get("api_hash"))
    return web.json_response(await tg_of(req).state())


async def h_phone(req):
    await tg_of(req).send_phone((await req.json()).get("phone"))
    return web.json_response(await tg_of(req).state())


async def h_code(req):
    await tg_of(req).send_code((await req.json()).get("code"))
    return web.json_response(await tg_of(req).state())


async def h_password(req):
    await tg_of(req).send_password((await req.json()).get("password"))
    return web.json_response(await tg_of(req).state())


async def h_dialogs(req):
    return web.json_response(await tg_of(req).dialogs())


async def h_history(req):
    return web.json_response(await tg_of(req).history(
        qint(req, "chat"), min(qint(req, "limit", 50), 100), qint(req, "offset_id", 0)))


async def h_send(req):
    reader = await req.multipart()
    fields, files = {}, []
    async for part in reader:
        if part.name == "files" and part.filename:
            name = re.sub(r'[\\/:*?"<>|]', "_", Path(part.filename).name) or "file"
            dest = CACHE / "uploads" / f"{int(time.time() * 1000)}_{name}"
            with open(dest, "wb") as f:
                while True:
                    chunk = await part.read_chunk()
                    if not chunk:
                        break
                    f.write(chunk)
            files.append(str(dest))
        else:
            fields[part.name] = (await part.text())
    text = fields.get("text", "")
    if not text.strip() and not files:
        raise ApiError("Пустое сообщение")
    reply = int(fields["reply_to"]) if fields.get("reply_to") else None
    edit = int(fields["edit_id"]) if fields.get("edit_id") else None
    msgs = await tg_of(req).send(int(fields["chat"]), text.strip(), reply, edit, files)
    return web.json_response(msgs)


async def h_delete(req):
    b = await req.json()
    await tg_of(req).delete(int(b["chat"]), [int(i) for i in b["ids"]])
    return web.json_response({"ok": True})


async def h_read(req):
    await tg_of(req).read(int((await req.json())["chat"]))
    return web.json_response({"ok": True})


async def h_avatar(req):
    p = await tg_of(req).avatar(qint(req, "chat"))
    if not p:
        return web.Response(status=404)
    return web.FileResponse(p, headers={"Cache-Control": "private, max-age=86400"})


def cd_header(name):
    safe = re.sub(r'[\r\n"]', "_", name)
    return f"attachment; filename=\"{safe.encode('ascii', 'replace').decode()}\"; filename*=UTF-8''{quote(name)}"


def enlarge(data: bytes, target: int = 720) -> bytes:
    """Плавно увеличить крошечное превью, которое Telegram присылает для закрытых
    платных медиа. Новых деталей это не добавляет, только убирает «квадраты»."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        while im.width * 2 <= target:
            im = im.resize((im.width * 2, im.height * 2), Image.BICUBIC)
        if im.width < target:
            im = im.resize((target, max(1, round(im.height * target / im.width))), Image.BICUBIC)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue()
    except Exception:  # noqa: BLE001
        return data


async def h_media(req):
    tg = tg_of(req)
    chat, mid = qint(req, "chat"), qint(req, "id")
    if req.query.get("thumb"):
        data = enlarge(await tg.thumb(chat, mid))
        return web.Response(body=data, content_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=3600"})
    path = await tg.media(chat, mid)
    if req.query.get("check"):
        return web.json_response({"ok": True})
    if req.query.get("dl"):
        name = req.query.get("name") or path.name
        want = Path(name).suffix.lower().lstrip(".")
        have = path.suffix.lower().lstrip(".")
        raster = {"jpg", "jpeg", "png", "webp", "bmp", "gif"}
        if want in raster and have in raster and want != have and not (
                {want, have} == {"jpg", "jpeg"}):
            from PIL import Image
            im = Image.open(path)
            fmt = {"jpg": "JPEG", "jpeg": "JPEG"}.get(want, want.upper())
            if fmt == "JPEG" and im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, fmt)
            return web.Response(
                body=buf.getvalue(),
                content_type=mimetypes.guess_type("x." + want)[0] or "application/octet-stream",
                headers={"Content-Disposition": cd_header(name)})
        return web.FileResponse(path, headers={"Content-Disposition": cd_header(name)})
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


async def h_ws(req):
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(req)
    tg = tg_of(req)
    tg.sockets.add(ws)
    try:
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                break
    finally:
        tg.sockets.discard(ws)
    return ws


def make_app(demo=False, origins=None, token=None):
    app = web.Application(middlewares=[guard], client_max_size=2 * 1024 ** 3)
    app["tg"] = Demo() if demo else Tg()
    app["origins"] = set(origins or [])
    app["token"] = token or load_token()
    app.router.add_get("/", h_index)
    app.router.add_get("/api/state", h_state)
    app.router.add_post("/api/config", h_config)
    app.router.add_post("/api/phone", h_phone)
    app.router.add_post("/api/code", h_code)
    app.router.add_post("/api/password", h_password)
    app.router.add_get("/api/dialogs", h_dialogs)
    app.router.add_get("/api/history", h_history)
    app.router.add_post("/api/send", h_send)
    app.router.add_post("/api/delete", h_delete)
    app.router.add_post("/api/read", h_read)
    app.router.add_get("/api/avatar", h_avatar)
    app.router.add_get("/api/media", h_media)
    app.router.add_get("/ws", h_ws)

    async def on_start(a):
        if demo:
            asyncio.ensure_future(a["tg"].incoming_later())

    async def on_stop(a):
        c = a["tg"].client
        if c:
            await c.disconnect()
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--demo", action="store_true", help="тестовые данные без входа")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--allow-origin", action="append", default=[],
                    help="разрешить страницу с этого адреса, например https://имя.github.io")
    a = ap.parse_args()
    url = f"http://127.0.0.1:{a.port}"
    origins = load_origins(a.allow_origin)
    token = load_token()
    print(f"Мой Телеграм (веб) запущен: {url}")
    if origins:
        print("Разрешены страницы с адресов: " + ", ".join(sorted(origins)))
        print(f"Код доступа для них: {token}")
    else:
        print("Подключение со сторонних страниц (GitHub Pages) выключено.")
        print("Чтобы включить: создайте файл origin.txt с адресом, например https://имя.github.io")
    print("Закройте это окно, чтобы остановить сервер.")
    if not a.no_browser:
        import threading
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    web.run_app(make_app(a.demo, origins, token), host="127.0.0.1", port=a.port, print=None)


if __name__ == "__main__":
    sys.exit(main())
