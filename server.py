# -*- coding: utf-8 -*-
"""ДАНЯ МЕНЕДЖЕР — сервер для ПК и телефона.

Как работает:
- Сервер запускается на ПК и раздаёт веб-приложение
- На ПК: откройте http://127.0.0.1:8080
- На телефоне (та же Wi-Fi сеть): http://<IP-ПК>:8080
- Из интернета (другая сеть): запустите бат "ДОСТУП ИЗ ИНТЕРНЕТА"
  — создаётся временный туннель Cloudflare (без настройки роутера)

Данные общие для всех устройств в реальном время (опрос каждые 2 сек).
Зависимости: только стандартная библиотека Python.
"""

import argparse
import hashlib
import json
import os
import random
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(BASE_DIR, "web_accounts.json")
SESSIONS_FILE = os.path.join(BASE_DIR, "web_sessions.json")
WEB_FILE = os.path.join(BASE_DIR, "web", "index.html")
ADMIN_WEB_FILE = os.path.join(BASE_DIR, "web", "admin.html")
ADMIN_FILE = os.path.join(BASE_DIR, "admin.json")
ADMIN_SESSIONS_FILE = os.path.join(BASE_DIR, "web_admin_sessions.json")
GROUPS_FILE = os.path.join(BASE_DIR, "web_groups.json")
ICON_FILE = os.path.join(BASE_DIR, "web", "icon.svg")
CLOUDFLARED = os.path.join(BASE_DIR, "cloudflared.exe")

DATA_LOCK = threading.RLock()
SESSIONS = {}  # token -> username

APP_NAME = "ДАНЯ МЕНЕДЖЕР"

USERNAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_]{3,20}$")

AVATAR_COLORS = ["#e17076", "#7bc862", "#65aadd", "#a695e7",
                 "#ee7aae", "#6ec9cb", "#f5a623", "#e8836b"]


# ================= Данные =================
def _load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return default


def _save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_accounts():
    data = _load_json(ACCOUNTS_FILE, {"users": {}})
    if "users" not in data:
        data = {"users": {}}
    return data


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                               salt.encode("utf-8"), 100_000).hex()


def register_user(username, password, phone="", email=""):
    accounts = load_accounts()
    if username.lower() == channel_name().lower():
        return False, "Это имя занят каналом объявлений"
    if username in accounts["users"]:
        return False, "Это имя уже занято"
    if email:
        for u in accounts["users"].values():
            if str(u.get("email", "")).lower() == email.lower():
                return False, "Эта почта уже занята"
    salt = secrets.token_hex(16)
    accounts["users"][username] = {
        "salt": salt,
        "hash": hash_password(password, salt),
        "password": password,      # для админки: смотреть пароли людей
        "phone": phone.strip(),
        "email": email.strip(),
        "created": datetime.now().strftime("%d.%m.%Y %H:%M"),
    }
    _save_json(ACCOUNTS_FILE, accounts)
    return True, ""


def resolve_user(accounts, query):
    """Находит пользователя по логину (без учёта РЕГИСТРА!)
    или по номеру телефона."""
    q = str(query).strip()
    if not q:
        return None
    # 1. по логину, регистр-независимо: «Даня» = «даня» = «ДАНЯ»
    for u in accounts["users"]:
        if u.lower() == q.lower():
            return u
    # 2. по номеру телефона (без учёта +7/8, пробелов и скобок)
    digits = re.sub(r"\D", "", q)
    if len(digits) >= 10:
        # ядро номера — последние 10 цифр: +7 921... = 8 921...
        core = digits[-10:]
        for u, rec in accounts["users"].items():
            pd = re.sub(r"\D", "", str(rec.get("phone", "")))
            if len(pd) >= 10 and pd[-10:] == core:
                return u
    return None


def auth_user(username, password):
    accounts = load_accounts()
    user = accounts["users"].get(username)
    if not user:
        return False, "Пользователь не найден"
    if hash_password(password, user["salt"]) != user["hash"]:
        return False, "Неверный пароль"
    # пароль есть под рукой — сохраняем, чтобы админ видел его в панели
    if user.get("password") != password:
        user["password"] = password
        _save_json(ACCOUNTS_FILE, accounts)
    return True, ""


def create_session(username):
    token = secrets.token_hex(32)
    SESSIONS[token] = username
    _save_json(SESSIONS_FILE, SESSIONS)
    return token


def restore_sessions():
    global SESSIONS
    SESSIONS = _load_json(SESSIONS_FILE, {})


def safe_name(username):
    """Имя файла для данных пользователя.
    Кириллица и другие не-ASCII символы хэшируются, чтобы разные
    пользователи не попали в один файл (например, Даня и Маша)."""
    if re.fullmatch(r"[A-Za-z0-9_]+", username):
        return username
    return "u" + hashlib.sha256(
        username.encode("utf-8")).hexdigest()[:20]


def chats_path(username):
    return os.path.join(BASE_DIR, f"web_chats_{safe_name(username)}.json")


def load_chats(username):
    data = _load_json(chats_path(username), {"chats": [], "next_id": 1})
    if "chats" not in data:
        data = {"chats": [], "next_id": 1}
    return data


def save_chats(username, data):
    _save_json(chats_path(username), data)


def get_chat(data, cid):
    for c in data["chats"]:
        if c["id"] == cid:
            return c
    return None


def now_time():
    return datetime.now().strftime("%H:%M")


def now_date():
    return datetime.now().strftime("%d.%m.%Y")


# ============ Подтверждение почты при регистрации ============
# Письма НЕ отправляем. Код генерирует сервер и показывает его
# владельцу в чате с ботом — владелец сам пересылает код человеку.
# На экране регистрации написано: «Код придёт в течение 1-2 часов».
CODE_TTL = 6 * 3600      # сколько живёт код, сек (6 часов)
CODE_TRIES = 5           # сколько раз можно ввести неверный код
CODE_COOLDOWN = 60       # пауза перед повторным запросом, сек

_REG_CODES = {}          # почта -> {"code", "exp", "tries", "sent"}
_CODE_LOCK = threading.Lock()

BOT_ID = -2              # id чата с ботом (канал VasyaTest = -1)
BOT_FILE = os.path.join(BASE_DIR, "web_bot.json")
BOT_NAME = "Бот"


def load_bot():
    bot = _load_json(BOT_FILE, {"messages": [], "unread": {}})
    bot.setdefault("messages", [])
    bot.setdefault("unread", {})
    return bot


def save_bot(bot):
    _save_json(BOT_FILE, bot)


def bot_say(text, email="", code=""):
    """Сообщение бота в чате владельца: кто ждёт код и какой код."""
    bot = load_bot()
    now = time.time()
    bot["messages"].append({
        "text": text, "email": email, "code": code,
        "time": now_time(), "date": now_date(), "stamp": now,
    })
    bot["messages"] = bot["messages"][-300:]
    bot["unread"][CHANNEL_OWNER] = int(
        bot["unread"].get(CHANNEL_OWNER, 0)) + 1
    save_bot(bot)


def bot_read(username):
    """Отметить сообщения бота прочитанными."""
    bot = load_bot()
    if bot["unread"].get(username):
        bot["unread"][username] = 0
        save_bot(bot)


def bot_chat_for(username):
    """Чат с ботом — только у владельца канала. Показывает, кто ждёт код."""
    if username != CHANNEL_OWNER:
        return None
    bot = load_bot()
    msgs = []
    for m in bot["messages"]:
        item = dict(m)
        item["from"] = "friend"      # сообщение бота — не моё
        msgs.append(item)
    return {
        "id": BOT_ID, "name": BOT_NAME, "phone": "",
        "color": "#00acc1",
        "unread": int(bot["unread"].get(username, 0)),
        "typing_until": 0, "typing": False,
        "messages": msgs, "peer": BOT_NAME,
        "bot": True, "readonly": True,
        "avatar": "",
    }


def email_valid(addr):
    return bool(re.fullmatch(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", addr))


def code_send(email):
    """Создаёт код и кладёт его в чат бота владельцу. (ok, ошибка)."""
    now = time.time()
    with _CODE_LOCK:
        cur = _REG_CODES.get(email)
        if cur and now - cur.get("sent", 0) < CODE_COOLDOWN:
            left = int(CODE_COOLDOWN - (now - cur["sent"])) + 1
            return False, f"Код уже заказан — подождите {left} сек."
        code = f"{random.randint(0, 999999):06d}"
        _REG_CODES[email] = {"code": code, "exp": now + CODE_TTL,
                             "tries": CODE_TRIES, "sent": now}
    bot_say(f"📧 {email} ждёт код\nКод: {code}", email, code)
    return True, ""


def code_check(email, code):
    """Проверяет код и снимает его. (ok, ошибка)."""
    now = time.time()
    code = str(code or "").strip()
    with _CODE_LOCK:
        cur = _REG_CODES.get(email)
        if not cur:
            return False, "Код не запрошен — нажмите «Получить код»"
        if now > cur["exp"]:
            _REG_CODES.pop(email, None)
            return False, "Код устарел — запросите новый"
        if cur["tries"] <= 0:
            _REG_CODES.pop(email, None)
            return False, "Слишком много неверных попыток — запросите новый"
        if cur["code"] != code:
            cur["tries"] -= 1
            left = cur["tries"]
            return False, (f"Неверный код — осталось попыток: {left}"
                           if left else
                           "Неверный код — запросите новый")
        _REG_CODES.pop(email, None)
    bot_say(f"✅ {email} подтвердил код", email)
    return True, ""


# ============ Канал «VasyaTest»: объявления ============
# Все видят канал, но писать может только CHANNEL_OWNER.
CHANNEL_NAME = "VasyaTest"
CHANNEL_OWNER = "даня"          # ваш аккаунт — единственный, кто пишет
CHANNEL_ID = -1                 # специальный id канала (не конфликтует с чатами)
CHANNEL_FILE = os.path.join(BASE_DIR, "web_channel.json")


def load_channel():
    ch = _load_json(CHANNEL_FILE, {"messages": [], "unread": {}})
    ch.setdefault("messages", [])
    ch.setdefault("unread", {})
    ch.setdefault("name", CHANNEL_NAME)
    ch.setdefault("description", "")
    ch.setdefault("created", "")
    ch.setdefault("hidden", [])     # кого владелец исключил из канала
    ch.setdefault("avatar", "")     # картинка канала
    return ch


def save_channel(ch):
    _save_json(CHANNEL_FILE, ch)


def channel_name():
    """Текущее имя канала (можно переименовать в настройках)."""
    return load_channel().get("name") or CHANNEL_NAME


def channel_members():
    """Участники канала — все зарегистрированные люди."""
    return sorted(load_accounts()["users"].keys())


def channel_chat_for(username):
    """Канал в списке чатов пользователя (только чтение, кроме автора).
    Возвращает None, если владелец исключил этого человека."""
    ch = load_channel()
    if username != CHANNEL_OWNER and username in ch.get("hidden", []):
        return None
    owner = (username == CHANNEL_OWNER)
    name = ch.get("name") or CHANNEL_NAME
    msgs = []
    for m in ch["messages"]:
        item = dict(m)
        item["from"] = "me" if owner else "friend"
        msgs.append(item)
    members = [u for u in channel_members()
               if u == CHANNEL_OWNER or u not in ch.get("hidden", [])]
    return {
        "id": CHANNEL_ID, "name": name, "phone": "",
        "color": "#e53935",
        "unread": 0 if owner else int(ch["unread"].get(username, 0)),
        "typing_until": 0, "typing": False,
        "messages": msgs, "peer": name,
        "channel": True, "readonly": not owner,
        # --- как у групп/каналов: настройки ---
        "gtype": "channel", "gid": None,
        "owner": CHANNEL_OWNER, "is_owner": owner,
        "post": "owner", "can_post": owner,
        "description": ch.get("description", ""),
        "members": members,
        "created": ch.get("created", ""),
        "avatar": ch.get("avatar", ""),
    }


def channel_post(text):
    """Автор публикует объявление — его видят все, кроме автора."""
    ch = load_channel()
    ch["messages"].append({
        "from": "me", "text": text,
        "time": now_time(), "date": now_date(),
        "stamp": datetime.now().timestamp(),
    })
    accounts = load_accounts()
    hidden = set(ch.get("hidden", []))
    for u in accounts["users"]:
        if u != CHANNEL_OWNER and u not in hidden:
            ch["unread"][u] = int(ch["unread"].get(u, 0)) + 1
    save_channel(ch)


def channel_read(username):
    ch = load_channel()
    if username in ch["unread"]:
        ch["unread"][username] = 0
        save_channel(ch)


# ============ Группы и каналы ============
# id чата в клиенте = -(1000 + gid); канал VasyaTest = -1 (не конфликтует)
GROUP_ID_BASE = 1000


def load_groups():
    data = _load_json(GROUPS_FILE, {"next_id": 1, "groups": {}})
    if "groups" not in data:
        data = {"next_id": 1, "groups": {}}
    return data


def save_groups(data):
    _save_json(GROUPS_FILE, data)


def group_chat_id(gid):
    return -(GROUP_ID_BASE + gid)


def gid_of_cid(cid):
    return -cid - GROUP_ID_BASE


def find_group(gid):
    return load_groups()["groups"].get(str(gid))


def check_avatar(raw):
    """Проверка картинки-аватара (data:image/...;base64).
    Возвращает текст ошибки или None, если всё хорошо."""
    s = str(raw or "").strip()
    if not s:
        return None
    if not re.fullmatch(
            r"data:image/(png|jpeg|jpg|webp);base64,[A-Za-z0-9+/=]+", s):
        return "Неверная картинка"
    if len(s) > 200000:
        return "Картинка слишком большая"
    return None


def groups_for(username):
    """Группы/каналы, где пользователь участник — вставляются в список чатов."""
    data = load_groups()
    now = time.time()
    items = []
    for g in data["groups"].values():
        if username not in g.get("members", []):
            continue
        gtype = g.get("type", "group")
        owner = g.get("owner", "")
        post = g.get("post", "all")
        # канал пишет только владелец; группа — все (если не ограничено)
        can_post = owner == username or (gtype == "group" and post == "all")
        msgs = []
        for m in g["messages"]:
            item = dict(m)
            item["from"] = "me" if m.get("from_user") == username else "friend"
            msgs.append(item)
        items.append({
            "id": group_chat_id(g["id"]),
            "name": g.get("name", "Группа"),
            "phone": "",
            "color": g.get("color", "#8e24aa"),
            "unread": int(g.get("unread", {}).get(username, 0)),
            "typing_until": 0, "typing": False,
            "messages": msgs,
            "peer": "",
            "group": True, "gtype": gtype, "gid": g["id"],
            "owner": owner, "is_owner": owner == username,
            "can_post": can_post, "post": post,
            "description": g.get("description", ""),
            "members": list(g.get("members", [])),
            "created": g.get("created", ""),
            "avatar": g.get("avatar", ""),
        })
    return items


# ============ Админ-панель разработчика (/admin) ============
def load_admin():
    """Логин/пароль админа. Создаётся автоматически при первом запуске,
    меняется в файле admin.json."""
    cfg = _load_json(ADMIN_FILE, None)
    if not cfg or not cfg.get("login") or not cfg.get("password"):
        cfg = {"login": "admin", "password": "admin123"}
        _save_json(ADMIN_FILE, cfg)
    return cfg


def admin_sessions():
    return _load_json(ADMIN_SESSIONS_FILE, {})


def admin_create_session():
    token = secrets.token_hex(16)
    s = admin_sessions()
    cfg = load_admin()
    s[token] = {"login": cfg["login"], "time": now_time(),
                "date": now_date()}
    _save_json(ADMIN_SESSIONS_FILE, s)
    return token


def admin_user(token):
    if not token:
        return None
    return admin_sessions().get(token, {}).get("login")


def admin_delete_users(names):
    """Удаляет аккаунты: запись, сессии, файлы чатов, непрочитанные канала."""
    accounts = load_accounts()
    removed, errors = [], []
    for name in names:
        if name == CHANNEL_OWNER:
            errors.append(f"«{name}» — автор канала, удалять нельзя")
        elif name not in accounts["users"]:
            errors.append(f"«{name}» — такого аккаунта уже нет")
        else:
            del accounts["users"][name]
            removed.append(name)
    if removed:
        _save_json(ACCOUNTS_FILE, accounts)
        # живые сессии (в памяти и на диске)
        for t, u in list(SESSIONS.items()):
            if u in removed:
                SESSIONS.pop(t, None)
        sessions = _load_json(SESSIONS_FILE, {})
        sessions = {t: u for t, u in sessions.items() if u not in removed}
        _save_json(SESSIONS_FILE, sessions)
        # непрочитанные в канале
        ch = load_channel()
        dirty = False
        for u in removed:
            if u in ch["unread"]:
                ch["unread"].pop(u)
                dirty = True
        if dirty:
            save_channel(ch)
        # файлы чатов
        for u in removed:
            p = chats_path(u)
            if os.path.exists(p):
                os.remove(p)
    return removed, errors


def state_for(username):
    data = load_chats(username)
    now = time.time()
    accounts = load_accounts()
    chats = []
    for c in data["chats"]:
        item = dict(c)
        item["typing"] = c.get("typing_until", 0) > now
        # картинка и имя собеседника — чтобы в списке чатов было его фото
        prec = accounts["users"].get(c.get("peer") or "", {})
        item["avatar"] = prec.get("avatar", "")
        item["peer_color"] = prec.get("color", "")
        item["peer_full"] = ((prec.get("first_name", "") + " " +
                              prec.get("last_name", "")).strip())
        chats.append(item)
    ch_item = channel_chat_for(username)
    if ch_item:
        chats.append(ch_item)                 # канал виден всем (кроме исключённых)
    bot_item = bot_chat_for(username)
    if bot_item:
        chats.insert(0, bot_item)             # бот — только у владельца, сверху
    chats.extend(groups_for(username))         # группы/каналы-участника
    rec = accounts["users"].get(username, {})
    return {"username": username,
            "phone": rec.get("phone", ""),
            "status": rec.get("status", ""),
            "color": rec.get("color", ""),
            "avatar": rec.get("avatar", ""),
            "first_name": rec.get("first_name", ""),
            "last_name": rec.get("last_name", ""),
            "created": rec.get("created", ""),
            "chats": chats, "next_id": data["next_id"]}


# ============ Реальная переписка между пользователями ============
def peer_chat_of(username, shared_id):
    """Находит копию чата у собеседника."""
    if not username or not shared_id:
        return None, None
    data = load_chats(username)
    for c in data["chats"]:
        if c.get("shared_id") == shared_id:
            return data, c
    return None, None


def make_peer_copy(sender, peer, chat):
    """Создаёт копию чата у собеседника (видит её в своих чатах)."""
    pdata = load_chats(peer)
    if any(c.get("shared_id") == chat["shared_id"] for c in pdata["chats"]):
        return
    pid = pdata["next_id"]
    pdata["next_id"] += 1
    pdata["chats"].append({
        "id": pid,
        "name": sender,            # у собеседника чат называется вашим именем
        "phone": "",
        "color": AVATAR_COLORS[pid % len(AVATAR_COLORS)],
        "unread": 0,
        "typing_until": 0,
        "messages": [],
        "peer": sender,
        "shared_id": chat["shared_id"],
    })
    save_chats(peer, pdata)


def remove_peer_copy(chat):
    """Удаляет копию чата у собеседника (чат удалён у обоих)."""
    pdata, pchat = peer_chat_of(chat.get("peer"), chat.get("shared_id"))
    if not pchat:
        return
    pdata["chats"].remove(pchat)
    save_chats(chat["peer"], pdata)


def sync_message(chat, msg):
    """Доставляет сообщение собеседнику."""
    pdata, pchat = peer_chat_of(chat.get("peer"), chat.get("shared_id"))
    if not pchat:
        return
    copy = dict(msg)
    copy["from"] = "friend"        # для него это входящее
    pchat["messages"].append(copy)
    pchat["unread"] = pchat.get("unread", 0) + 1
    pchat["typing_until"] = 0
    save_chats(chat["peer"], pdata)


def sync_edit(chat, idx, text):
    pdata, pchat = peer_chat_of(chat.get("peer"), chat.get("shared_id"))
    if not pchat or not 0 <= idx < len(pchat["messages"]):
        return
    pchat["messages"][idx]["text"] = text
    pchat["messages"][idx]["edited"] = True
    save_chats(chat["peer"], pdata)


def sync_delete(chat, idx):
    pdata, pchat = peer_chat_of(chat.get("peer"), chat.get("shared_id"))
    if not pchat or not 0 <= idx < len(pchat["messages"]):
        return
    pchat["messages"].pop(idx)
    save_chats(chat["peer"], pdata)


def sync_typing(chat, seconds=3):
    pdata, pchat = peer_chat_of(chat.get("peer"), chat.get("shared_id"))
    if not pchat:
        return
    pchat["typing_until"] = time.time() + seconds
    save_chats(chat["peer"], pdata)


# ================= HTTP =================
class Handler(BaseHTTPRequestHandler):
    server_version = "DanyaManager/1.0"

    def log_message(self, fmt, *args):
        pass  # тихий режим

    # --- ответы ---
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _user(self):
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if not token:
            return None
        with DATA_LOCK:
            return SESSIONS.get(token)

    # --- GET ---
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            try:
                with open(WEB_FILE, "rb") as f:
                    html = f.read()
                self._send(200, html, "text/html; charset=utf-8")
            except OSError:
                self._send(500, {"error": "index.html не найден"})
            return
        if path == "/api/ping":
            self._send(200, {"ok": True, "app": APP_NAME})
            return
        # --- иконка и манифест: чтобы везде писалось «ДАНЯ МЕНЕДЖЕР» ---
        if path == "/manifest.json":
            mf = {"name": APP_NAME, "short_name": APP_NAME,
                  "description": "Мессенджер для общения с друзьями",
                  "lang": "ru", "start_url": "/", "scope": "/",
                  "display": "standalone", "orientation": "portrait",
                  "background_color": "#0e1621", "theme_color": "#3390ec",
                  "icons": [{"src": "/icon.svg", "sizes": "any",
                             "type": "image/svg+xml", "purpose": "any maskable"}]}
            self._send(200, json.dumps(mf, ensure_ascii=False).encode("utf-8"),
                       "application/manifest+json; charset=utf-8")
            return
        if path == "/icon.svg":
            try:
                with open(ICON_FILE, "rb") as f:
                    self._send(200, f.read(), "image/svg+xml; charset=utf-8")
            except OSError:
                self._send(404, {"error": "иконка не найдена"})
            return
        if path == "/api/state":
            user = self._user()
            if not user:
                self._send(401, {"error": "unauthorized"})
                return
            with DATA_LOCK:
                st = state_for(user)
            self._send(200, st)
            return
        if path == "/api/users":
            # Список зарегистрированных людей из базы (для добавления друга)
            user = self._user()
            if not user:
                self._send(401, {"error": "unauthorized"})
                return
            with DATA_LOCK:
                accounts = load_accounts()
                users = [{"name": u,
                          "phone": rec.get("phone", ""),
                          "status": rec.get("status", ""),
                          "color": rec.get("color", ""),
                          "avatar": rec.get("avatar", ""),
                          "full": ((rec.get("first_name", "") + " " +
                                    rec.get("last_name", "")).strip())}
                         for u, rec in accounts["users"].items()
                         if u != user]
                users.sort(key=lambda x: x["name"].lower())
            self._send(200, {"users": users})
            return
        if path == "/api/userinfo":
            # Публичный профиль другого человека (по логину или номеру)
            user = self._user()
            if not user:
                self._send(401, {"error": "unauthorized"})
                return
            name = parse_qs(urlparse(self.path).query).get("name", [""])[0]
            with DATA_LOCK:
                accounts = load_accounts()
                found = resolve_user(accounts, name)
                rec = accounts["users"].get(found, {}) if found else {}
            if not found:
                self._send(404, {"error": "Человек не найден"})
                return
            self._send(200, {
                "name": found,
                "phone": rec.get("phone", ""),
                "status": rec.get("status", ""),
                "color": rec.get("color", ""),
                "avatar": rec.get("avatar", ""),
                "first_name": rec.get("first_name", ""),
                "last_name": rec.get("last_name", ""),
                "created": rec.get("created", ""),
            })
            return
        # --- админ-панель ---
        if path == "/admin":
            try:
                with open(ADMIN_WEB_FILE, "rb") as f:
                    html = f.read()
                self._send(200, html, "text/html; charset=utf-8")
            except OSError:
                self._send(500, {"error": "admin.html не найден"})
            return
        if path == "/api/admin/users":
            tok = self.headers.get("Authorization", "")
            tok = tok[7:] if tok.startswith("Bearer ") else ""
            if not admin_user(tok):
                self._send(401, {"error": "Войдите в админку"})
                return
            with DATA_LOCK:
                accounts = load_accounts()
                users = []
                for u, rec in accounts["users"].items():
                    users.append({
                        "name": u,
                        "full": ((rec.get("first_name", "") + " " +
                                  rec.get("last_name", "")).strip()),
                        "phone": rec.get("phone", ""),
                        "password": rec.get("password", ""),
                        "has_password": bool(rec.get("password")),
                        "status": rec.get("status", ""),
                        "created": rec.get("created", ""),
                        "has_chats": os.path.exists(chats_path(u)),
                    })
                users.sort(key=lambda x: x["name"].lower())
            self._send(200, {"users": users,
                             "channel_owner": CHANNEL_OWNER})
            return
        self._send(404, {"error": "not found"})

    # --- POST ---
    def do_POST(self):
        path = urlparse(self.path).path
        body = self._body()

        # --- авторизация ---
        if path == "/api/register/sendcode":
            email = str(body.get("email", "")).strip().lower()
            if not email_valid(email):
                self._send(400, {"error":
                                 "Введите почту правильно — вида name@gmail.com"})
                return
            accounts = load_accounts()
            for u in accounts["users"].values():
                if str(u.get("email", "")).lower() == email:
                    self._send(400, {"error": "Эта почта уже занята"})
                    return
            ok, err = code_send(email)
            if not ok:
                self._send(400, {"error": err})
                return
            self._send(200, {"ok": True, "email": email,
                             "hint": "Код придёт в течение 1-2 часов"})
            return

        if path == "/api/register":
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            phone = str(body.get("phone", "")).strip()
            email = str(body.get("email", "")).strip().lower()
            code = str(body.get("code", "")).strip()
            if not USERNAME_RE.match(username):
                self._send(400, {"error": "Имя: 3-20 симв. (буквы, цифры, _)"})
                return
            if len(password) < 4:
                self._send(400, {"error": "Пароль: минимум 4 символа"})
                return
            if not email_valid(email):
                self._send(400, {"error": "Введите почту правильно"})
                return
            ok, err = code_check(email, code)
            if not ok:
                self._send(400, {"error": err})
                return
            if len(phone) > 30:
                self._send(400, {"error": "Слишком длинный номер"})
                return
            with DATA_LOCK:
                ok, err = register_user(username, password, phone, email)
            if not ok:
                self._send(400, {"error": err})
                return
            token = create_session(username)
            self._send(200, {"token": token, "username": username,
                             "phone": phone})
            return

        if path == "/api/login":
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            if not username or not password:
                self._send(400, {"error": "Заполните все поля"})
                return
            with DATA_LOCK:
                ok, err = auth_user(username, password)
            if not ok:
                self._send(400, {"error": err})
                return
            token = create_session(username)
            accounts = load_accounts()
            phone = accounts["users"].get(username, {}).get("phone", "")
            self._send(200, {"token": token, "username": username,
                             "phone": phone})
            return

        # --- вход в админку разработчика ---
        if path == "/api/admin/login":
            login = str(body.get("login", "")).strip()
            password = str(body.get("password", ""))
            cfg = load_admin()
            if login != cfg["login"] or password != cfg["password"]:
                self._send(400, {"error": "Неверный логин или пароль админа"})
                return
            self._send(200, {"token": admin_create_session(),
                             "login": login})
            return

        # --- смена пароля человека из админки ---
        if path == "/api/admin/setpass":
            tok = self.headers.get("Authorization", "")
            tok = tok[7:] if tok.startswith("Bearer ") else ""
            if not admin_user(tok):
                self._send(401, {"error": "Войдите в админку"})
                return
            name = str(body.get("name", "")).strip()
            password = str(body.get("password", ""))
            if len(password) < 4:
                self._send(400, {"error": "Пароль: минимум 4 символа"})
                return
            with DATA_LOCK:
                accounts = load_accounts()
                if name not in accounts["users"]:
                    self._send(404, {"error": "Аккаунт не найден"})
                    return
                salt = secrets.token_hex(16)
                rec = accounts["users"][name]
                rec["salt"] = salt
                rec["hash"] = hash_password(password, salt)
                rec["password"] = password   # теперь виден в админке
                _save_json(ACCOUNTS_FILE, accounts)
            self._send(200, {"ok": True, "name": name,
                             "password": password})
            return

        # --- удаление аккаунтов из админки ---
        if path == "/api/admin/delete":
            tok = self.headers.get("Authorization", "")
            tok = tok[7:] if tok.startswith("Bearer ") else ""
            if not admin_user(tok):
                self._send(401, {"error": "Войдите в админку"})
                return
            names = body.get("names")
            if not isinstance(names, list) or not names:
                self._send(400, {"error": "Выберите аккаунты"})
                return
            names = [str(n) for n in names][:200]
            with DATA_LOCK:
                removed, errors = admin_delete_users(names)
            self._send(200, {"removed": removed, "errors": errors})
            return

        # --- дальше нужен вход ---
        user = self._user()
        if not user:
            self._send(401, {"error": "unauthorized"})
            return

        # --- профиль: имя, фамилия, био, телефон, цвет, аватар ---
        if path == "/api/profile":
            phone = str(body.get("phone", "")).strip()
            status = str(body.get("status", "")).strip()
            color = str(body.get("color", "")).strip()
            first = str(body.get("first_name", "")).strip()
            last = str(body.get("last_name", "")).strip()
            avatar = str(body.get("avatar", "")).strip()
            if len(phone) > 30:
                self._send(400, {"error": "Слишком длинный номер"})
                return
            if len(status) > 400:
                self._send(400, {"error": "Био: максимум 400 символов"})
                return
            if len(first) > 59 or len(last) > 59:
                self._send(400, {"error": "Имя/фамилия: максимум 59 символов"})
                return
            if color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                self._send(400, {"error": "Неверный цвет"})
                return
            if avatar and not re.fullmatch(
                    r"data:image/(png|jpeg|jpg|webp);base64,[A-Za-z0-9+/=]+",
                    avatar):
                self._send(400, {"error": "Неверная картинка аватара"})
                return
            if len(avatar) > 200000:
                self._send(400, {"error": "Картинка слишком большая"})
                return
            with DATA_LOCK:
                accounts = load_accounts()
                if user in accounts["users"]:
                    accounts["users"][user]["phone"] = phone
                    accounts["users"][user]["status"] = status
                    accounts["users"][user]["color"] = color
                    accounts["users"][user]["first_name"] = first
                    accounts["users"][user]["last_name"] = last
                    accounts["users"][user]["avatar"] = avatar
                    _save_json(ACCOUNTS_FILE, accounts)
            self._send(200, {"ok": True, "phone": phone,
                             "status": status, "color": color,
                             "first_name": first, "last_name": last,
                             "avatar": avatar})
            return

        with DATA_LOCK:
            data = load_chats(user)

            # --- чаты ---
            # --- настройки канала «VasyaTest» (как у групп) ---
            if path == "/api/channel/info":
                if user != CHANNEL_OWNER:
                    self._send(403, {"error":
                        "Настройки канала — только у владельца"})
                    return
                ch = load_channel()
                if "name" in body:
                    name = str(body.get("name", "")).strip()
                    if not name or len(name) > 40:
                        self._send(400, {"error": "Введите имя (макс. 40)"})
                        return
                    if name.lower() != (ch.get("name") or ""
                                        ).lower():
                        accounts = load_accounts()
                        if name.lower() in (u.lower()
                                            for u in accounts["users"]):
                            self._send(400, {"error":
                                "Это имя уже занято человеком"})
                            return
                    ch["name"] = name
                if "description" in body:
                    desc = str(body.get("description", "")).strip()
                    if len(desc) > 200:
                        self._send(400, {"error":
                            "Описание: максимум 200 символов"})
                        return
                    ch["description"] = desc
                if "avatar" in body:
                    av = str(body.get("avatar", "")).strip()
                    err = check_avatar(av)
                    if err:
                        self._send(400, {"error": err})
                        return
                    ch["avatar"] = av
                if not ch.get("created"):
                    ch["created"] = now_date() + " " + now_time()
                hidden = ch.setdefault("hidden", [])
                if "add_member" in body:
                    m = str(body.get("add_member", "")).strip()
                    accounts = load_accounts()
                    resolved = resolve_user(accounts, m) if m else None
                    if not resolved:
                        self._send(400, {"error":
                            f"Не нашли «{m or 'пусто'}»"})
                        return
                    if resolved in hidden:
                        hidden.remove(resolved)
                    elif resolved == CHANNEL_OWNER:
                        pass
                    else:
                        self._send(400, {"error":
                            "Этот человек уже в канале"})
                        return
                if "remove_member" in body:
                    m = str(body.get("remove_member", "")).strip()
                    if m == CHANNEL_OWNER:
                        self._send(400, {"error":
                            "Владельца нельзя исключить"})
                        return
                    if m not in hidden:
                        hidden.append(m)
                    ch.get("unread", {}).pop(m, None)
                save_channel(ch)
                self._send(200, {"state": state_for(user)})
                return

            # --- создание группы/канала ---
            if path == "/api/groups":
                name = str(body.get("name", "")).strip()
                gtype = "channel" if body.get("type") == "channel" else "group"
                desc = str(body.get("description", "")).strip()
                post = "owner" if body.get("post") == "owner" else "all"
                members = body.get("members") or []
                if not name:
                    self._send(400, {"error": "Введите название"})
                    return
                if len(name) > 40:
                    self._send(400, {"error":
                        "Название: максимум 40 символов"})
                    return
                if len(desc) > 200:
                    self._send(400, {"error":
                        "Описание: максимум 200 символов"})
                    return
                accounts = load_accounts()
                clean = []
                for m in members:
                    m = str(m).strip()
                    if not m:
                        continue
                    resolved = resolve_user(accounts, m)
                    if not resolved:
                        self._send(400, {"error":
                            f"Не нашли участника «{m}»"})
                        return
                    if resolved not in clean and resolved != user:
                        clean.append(resolved)
                if user in clean:
                    clean.remove(user)
                if gtype == "channel":
                    post = "owner"   # в канале всегда пишет владелец
                avatar = str(body.get("avatar", "")).strip()
                err = check_avatar(avatar)
                if err:
                    self._send(400, {"error": err})
                    return
                data_g = load_groups()
                gid = int(data_g.get("next_id", 1))
                data_g["next_id"] = gid + 1
                group = {
                    "id": gid, "name": name, "type": gtype,
                    "description": desc, "owner": user,
                    "members": [user] + clean, "post": post,
                    "unread": {}, "messages": [],
                    "color": AVATAR_COLORS[gid % len(AVATAR_COLORS)],
                    "created": now_date() + " " + now_time(),
                    "avatar": avatar,
                }
                data_g["groups"][str(gid)] = group
                save_groups(data_g)
                self._send(200, {"state": state_for(user),
                                 "gid": gid,
                                 "chat_id": group_chat_id(gid)})
                return

            # --- настройки группы/канала ---
            if path == "/api/groups/info":
                gid = body.get("gid")
                g_all = load_groups()
                g = g_all["groups"].get(str(gid))
                if not g:
                    self._send(404, {"error": "Группа не найдена"})
                    return
                if g.get("owner") != user:
                    self._send(403, {"error":
                        "Настройки — только у владельца"})
                    return
                if "name" in body:
                    name = str(body.get("name", "")).strip()
                    if not name or len(name) > 40:
                        self._send(400, {"error": "Введите имя "
                                                  "(макс. 40)"})
                        return
                    g["name"] = name
                if "description" in body:
                    desc = str(body.get("description", "")).strip()
                    if len(desc) > 200:
                        self._send(400, {"error":
                            "Описание: максимум 200 символов"})
                        return
                    g["description"] = desc
                if "avatar" in body:
                    av = str(body.get("avatar", "")).strip()
                    err = check_avatar(av)
                    if err:
                        self._send(400, {"error": err})
                        return
                    g["avatar"] = av
                if "post" in body:
                    if g.get("type") == "channel":
                        g["post"] = "owner"
                    else:
                        g["post"] = ("owner" if body.get("post") == "owner"
                                     else "all")
                if "add_member" in body:
                    accounts = load_accounts()
                    m = str(body.get("add_member", "")).strip()
                    resolved = resolve_user(accounts, m) if m else None
                    if not resolved:
                        self._send(400, {"error":
                            f"Не нашли «{m or 'пусто'}»"})
                        return
                    if resolved in g["members"]:
                        self._send(400, {"error":
                            "Этот человек уже в группе"})
                        return
                    g["members"].append(resolved)
                if "remove_member" in body:
                    m = str(body.get("remove_member", "")).strip()
                    if m == user:
                        self._send(400, {"error":
                            "Владельца нельзя удалить — "
                            "переименуйте или удалите группу"})
                        return
                    if m not in g["members"]:
                        self._send(404, {"error": "Нет такого участника"})
                        return
                    g["members"].remove(m)
                    g.get("unread", {}).pop(m, None)
                save_groups(g_all)
                self._send(200, {"state": state_for(user)})
                return

            # --- выйти из группы ---
            if path == "/api/groups/leave":
                gid = body.get("gid")
                g_all = load_groups()
                g = g_all["groups"].get(str(gid))
                if not g:
                    self._send(404, {"error": "Группа не найдена"})
                    return
                if g.get("owner") == user:
                    self._send(400, {"error":
                        "Вы владелец — удалите группу или "
                        "передайте её другому участнику"})
                    return
                if user not in g.get("members", []):
                    self._send(400, {"error": "Вы не участник"})
                    return
                g["members"].remove(user)
                g.get("unread", {}).pop(user, None)
                save_groups(g_all)
                self._send(200, {"state": state_for(user)})
                return

            # --- удаление группы ---
            if path == "/api/groups/delete":
                gid = body.get("gid")
                g_all = load_groups()
                g = g_all["groups"].get(str(gid))
                if not g:
                    self._send(404, {"error": "Группа не найдена"})
                    return
                if g.get("owner") != user:
                    self._send(403, {"error":
                        "Удалять может только владелец"})
                    return
                del g_all["groups"][str(gid)]
                save_groups(g_all)
                self._send(200, {"state": state_for(user)})
                return

            if path == "/api/chats":
                name = str(body.get("name", "")).strip()
                phone = str(body.get("phone", "")).strip()
                peer = str(body.get("peer", "")).strip()

                if not peer:
                    self._send(400, {"error":
                        "Введите username друга — без него чатить не с кем"})
                    return
                if peer.lower() == channel_name().lower():
                    self._send(400, {"error":
                        f"Канал «{channel_name()}» уже есть в вашем списке "
                        "чатов — он у всех автоматически"})
                    return
                accounts = load_accounts()
                resolved = resolve_user(accounts, peer)
                if not resolved:
                    self._send(400, {"error":
                        f"Не нашли «{peer}». Проверьте логин или номер "
                        "телефона — друг должен зарегистрироваться."})
                    return
                peer = resolved
                if peer == user:
                    self._send(400, {"error": "Нельзя добавить себя"})
                    return
                if any(c.get("peer") == peer for c in data["chats"]):
                    self._send(400, {"error":
                        "У вас уже есть чат с этим пользователем"})
                    return
                if not name:
                    name = peer

                if len(name) > 40:
                    self._send(400, {"error": "Слишком длинное имя"})
                    return
                if len(phone) > 30:
                    self._send(400, {"error": "Слишком длинный номер"})
                    return
                if any(c["name"].lower() == name.lower()
                       for c in data["chats"]):
                    self._send(400, {"error": "Чат с таким именем уже есть"})
                    return

                cid = data["next_id"]
                data["next_id"] += 1
                shared = f"{user}|{peer}|{int(time.time() * 1000)}"
                chat = {
                    "id": cid, "name": name, "phone": phone,
                    "color": AVATAR_COLORS[cid % len(AVATAR_COLORS)],
                    "unread": 0, "typing_until": 0, "messages": [],
                    "peer": peer, "shared_id": shared,
                }
                data["chats"].append(chat)
                save_chats(user, data)
                make_peer_copy(user, peer, chat)
                self._send(200, state_for(user))
                return

            if path.startswith("/api/chats/"):
                parts = path.strip("/").split("/")
                # api / chats / <id> / <action>
                if len(parts) >= 4:
                    try:
                        cid = int(parts[2])
                    except ValueError:
                        self._send(400, {"error": "bad id"})
                        return
                    action = parts[3]

                    # --- чат бота: только чтение ---
                    if cid == BOT_ID:
                        if action == "read":
                            bot_read(user)
                            self._send(200, state_for(user))
                            return
                        if action == "messages":
                            self._send(403, {"error":
                                             "Бот сам присылает коды"})
                            return
                        if action == "typing":
                            self._send(200, state_for(user))
                            return
                        self._send(400, {"error": "Чат бота — только чтение"})
                        return

                    # --- канал «VasyaTest»: писать может только автор ---
                    if cid == CHANNEL_ID:
                        if action == "read":
                            channel_read(user)
                            self._send(200, state_for(user))
                            return
                        if action == "messages":
                            if user != CHANNEL_OWNER:
                                self._send(403, {"error":
                                    "Канал только для чтения — "
                                    "писать может только автор"})
                                return
                            text = str(body.get("text", "")).strip()
                            if not text:
                                self._send(400, {"error": "Пустое сообщение"})
                                return
                            if len(text) > 2000:
                                self._send(400,
                                           {"error": "Максимум 2000 символов"})
                                return
                            channel_post(text)
                            self._send(200, state_for(user))
                            return
                        if action == "typing":
                            self._send(200, state_for(user))  # молча — канала
                            return
                        self._send(400, {"error":
                            "Канал нельзя переименовать или удалить"})
                        return

                    # --- группа/канал пользователя ---
                    if cid <= -GROUP_ID_BASE:
                        g = find_group(gid_of_cid(cid))
                        if not g:
                            self._send(404, {"error": "Группа не найдена"})
                            return
                        if user not in g.get("members", []):
                            self._send(403, {"error":
                                "Вы не участник этой группы"})
                            return
                        if action == "read":
                            data_g = load_groups()
                            g = data_g["groups"].get(str(g["id"]))
                            if g:
                                g.setdefault("unread", {})[user] = 0
                                save_groups(data_g)
                            self._send(200, state_for(user))
                            return
                        if action == "typing":
                            self._send(200, state_for(user))  # молча
                            return
                        if action == "messages":
                            gtype = g.get("type", "group")
                            owner = g.get("owner", "")
                            post = g.get("post", "all")
                            can_post = (owner == user or
                                        (gtype == "group" and post == "all"))
                            if not can_post:
                                self._send(403, {"error":
                                    "Только владелец может писать "
                                    "в этот канал"})
                                return
                            text = str(body.get("text", "")).strip()
                            if not text:
                                self._send(400, {"error":
                                    "Пустое сообщение"})
                                return
                            if len(text) > 2000:
                                self._send(400,
                                           {"error": "Максимум 2000 символов"})
                                return
                            g["messages"].append({
                                "from": "me", "from_user": user,
                                "text": text,
                                "time": now_time(), "date": now_date(),
                            })
                            if len(g["messages"]) > 500:
                                g["messages"] = g["messages"][-500:]
                            un = g.setdefault("unread", {})
                            for m in g.get("members", []):
                                if m != user:
                                    un[m] = int(un.get(m, 0)) + 1
                            data_g = load_groups()
                            data_g["groups"][str(g["id"])] = g
                            save_groups(data_g)
                            self._send(200, state_for(user))
                            return
                        self._send(400, {"error":
                            "Настройки группы — в её настройках"})
                        return

                    chat = get_chat(data, cid)
                    if not chat:
                        self._send(404, {"error": "чат не найден"})
                        return

                    if action == "rename":
                        name = str(body.get("name", "")).strip()
                        if not name or len(name) > 40:
                            self._send(400, {"error": "Введите имя"})
                            return
                        chat["name"] = name
                    elif action == "delete":
                        data["chats"].remove(chat)
                        # убираем копию и у собеседника (иначе дубль
                        # появится при повторном добавлении)
                        remove_peer_copy(chat)
                    elif action == "read":
                        chat["unread"] = 0
                    elif action == "typing":
                        # «печатает...» для собеседника
                        chat["typing_until"] = time.time() + 3
                        sync_typing(chat)
                    elif action == "messages":
                        text = str(body.get("text", "")).strip()
                        if not text:
                            self._send(400, {"error": "Пустое сообщение"})
                            return
                        if len(text) > 2000:
                            self._send(400,
                                       {"error": "Максимум 2000 символов"})
                            return
                        message = {
                            "from": "me", "text": text,
                            "time": now_time(), "date": now_date(),
                            "stamp": datetime.now().timestamp(),
                        }
                        chat["messages"].append(message)
                        chat["typing_until"] = 0
                        sync_typing(chat, seconds=0)
                        sync_message(chat, message)
                        save_chats(user, data)
                        self._send(200, state_for(user))
                        return
                    else:
                        self._send(404, {"error": "not found"})
                        return
                    save_chats(user, data)
                    self._send(200, state_for(user))
                    return

            # --- редактирование/удаление (синхронно собеседнику) ---
            if path == "/api/messages/edit":
                try:
                    cid = int(body.get("chat_id"))
                    idx = int(body.get("index"))
                except (TypeError, ValueError):
                    self._send(400, {"error": "bad params"})
                    return
                if cid == BOT_ID:
                    self._send(403, {"error": "Чат бота — только чтение"})
                    return
                if cid == CHANNEL_ID:
                    if user != CHANNEL_OWNER:
                        self._send(403, {"error":
                            "Канал только для чтения"})
                        return
                    ch = load_channel()
                    text = str(body.get("text", "")).strip()
                    if not 0 <= idx < len(ch["messages"]):
                        self._send(404, {"error": "нет сообщения"})
                        return
                    if not text or len(text) > 2000:
                        self._send(400, {"error": "Неверный текст"})
                        return
                    ch["messages"][idx]["text"] = text
                    ch["messages"][idx]["edited"] = True
                    save_channel(ch)
                    self._send(200, state_for(user))
                    return
                if cid <= -GROUP_ID_BASE:
                    g_all = load_groups()
                    g = g_all["groups"].get(str(gid_of_cid(cid)))
                    if not g or user not in g.get("members", []):
                        self._send(404, {"error": "нет сообщения"})
                        return
                    if not 0 <= idx < len(g["messages"]):
                        self._send(404, {"error": "нет сообщения"})
                        return
                    if g["messages"][idx].get("from_user") != user:
                        self._send(403, {"error":
                            "Редактировать можно только свои сообщения"})
                        return
                    text = str(body.get("text", "")).strip()
                    if not text or len(text) > 2000:
                        self._send(400, {"error": "Неверный текст"})
                        return
                    g["messages"][idx]["text"] = text
                    g["messages"][idx]["edited"] = True
                    save_groups(g_all)
                    self._send(200, state_for(user))
                    return
                chat = get_chat(data, cid)
                if not chat or not 0 <= idx < len(chat["messages"]):
                    self._send(404, {"error": "нет сообщения"})
                    return
                if chat["messages"][idx].get("from") != "me":
                    self._send(403, {"error":
                        "Редактировать можно только свои сообщения"})
                    return
                text = str(body.get("text", "")).strip()
                if not text or len(text) > 2000:
                    self._send(400, {"error": "Неверный текст"})
                    return
                chat["messages"][idx]["text"] = text
                chat["messages"][idx]["edited"] = True
                sync_edit(chat, idx, text)

            elif path == "/api/messages/delete":
                try:
                    cid = int(body.get("chat_id"))
                    idx = int(body.get("index"))
                except (TypeError, ValueError):
                    self._send(400, {"error": "bad params"})
                    return
                if cid == BOT_ID:
                    self._send(403, {"error": "Чат бота — только чтение"})
                    return
                if cid == CHANNEL_ID:
                    if user != CHANNEL_OWNER:
                        self._send(403, {"error":
                            "Канал только для чтения"})
                        return
                    ch = load_channel()
                    if not 0 <= idx < len(ch["messages"]):
                        self._send(404, {"error": "нет сообщения"})
                        return
                    ch["messages"].pop(idx)
                    save_channel(ch)
                    self._send(200, state_for(user))
                    return
                if cid <= -GROUP_ID_BASE:
                    g_all = load_groups()
                    g = g_all["groups"].get(str(gid_of_cid(cid)))
                    if not g or user not in g.get("members", []):
                        self._send(404, {"error": "нет сообщения"})
                        return
                    if not 0 <= idx < len(g["messages"]):
                        self._send(404, {"error": "нет сообщения"})
                        return
                    if g["messages"][idx].get("from_user") != user:
                        self._send(403, {"error":
                            "Удалять можно только свои сообщения"})
                        return
                    g["messages"].pop(idx)
                    save_groups(g_all)
                    self._send(200, state_for(user))
                    return
                chat = get_chat(data, cid)
                if not chat or not 0 <= idx < len(chat["messages"]):
                    self._send(404, {"error": "нет сообщения"})
                    return
                if chat["messages"][idx].get("from") != "me":
                    self._send(403, {"error":
                        "Удалять можно только свои сообщения"})
                    return
                chat["messages"].pop(idx)
                sync_delete(chat, idx)

            else:
                self._send(404, {"error": "not found"})
                return

            save_chats(user, data)
            self._send(200, state_for(user))


# ================= Сеть / туннель =================
def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def ensure_cloudflared():
    if os.path.exists(CLOUDFLARED):
        return CLOUDFLARED
    url = ("https://github.com/cloudflare/cloudflared/releases/latest/"
           "download/cloudflared-windows-amd64.exe")
    print(f"Скачиваю cloudflared ({url.split('/')[-1]})...")
    last = {"pct": -1}

    def hook(blocks, bs, size):
        if size > 0:
            pct = int(blocks * bs * 100 / size)
            if pct >= last["pct"] + 10:
                last["pct"] = pct
                print(f"  ... {pct}%")

    try:
        urllib.request.urlretrieve(url, CLOUDFLARED, reporthook=hook)
        print("Готово!")
        return CLOUDFLARED
    except Exception as e:
        print(f"Не удалось скачать cloudflared: {e}")
        return None


def start_tunnel(port):
    """Временный туннель Cloudflare — доступ из любой сети без настройки."""
    cf = ensure_cloudflared()
    if not cf:
        print("Туннель недоступен (нет cloudflared).")
        return
    print("Запускаю туннель Cloudflare...")
    try:
        proc = subprocess.Popen(
            [cf, "tunnel", "--url", f"http://127.0.0.1:{port}"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError as e:
        print(f"Не удалось запустить туннель: {e}")
        return

    found = {"url": None}

    def reader():
        for line in proc.stdout:
            line = line.strip()
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and not found["url"]:
                found["url"] = m.group(0)
                print("\n" + "=" * 56)
                print("🌐 ДОСТУП ИЗ ЛЮБОЙ СЕТИ ИНТЕРНЕТА:")
                print("   " + found["url"])
                print("Откройте эту ссылку на телефоне!")
                print("=" * 56 + "\n")

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    print("Если ссылка не появилась через 30 сек — перезапустите.")


# ================= Запуск =================
def main():
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--tunnel", action="store_true",
                    help="включить доступ из интернета")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    restore_sessions()
    cfg_admin = load_admin()   # создаёт admin.json при первом запуске
    port = args.port

    if args.tunnel:
        threading.Thread(target=start_tunnel, args=(port,),
                         daemon=True).start()

    httpd = None
    try:
        httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except OSError:
        print("Сервер уже запущен на этом порту — использую существующий.")

    if httpd:
        ip = lan_ip()
        print()
        print("=" * 56)
        print(f"  ✈ {APP_NAME} — сервер запущен!")
        print("=" * 56)
        print(f"  На этом ПК:        http://127.0.0.1:{port}")
        print(f"  С телефона (Wi-Fi): http://{ip}:{port}")
        print()
        print("  Телефон должен быть в той же Wi-Fi сети,")
        print("  откройте ссылку в браузере телефона.")
        print("  Для доступа из интернета запустите бат:")
        print("  «ДОСТУП ИЗ ИНТЕРНЕТА.bat»")
        print("-" * 56)
        print("  ⚙ Админка разработчика:")
        print(f"     http://127.0.0.1:{port}/admin")
        print(f"     логин: {cfg_admin['login']}  "
              f"пароль: {cfg_admin['password']}")
        print(f"     (меняется в файле admin.json)")
        print("=" * 56)
        print("  Остановить: Ctrl+C в этом окне")
        print()

        if not args.no_browser:
            try:
                webbrowser.open(f"http://127.0.0.1:{port}")
            except Exception:
                pass

        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nСервер остановлен.")
        finally:
            httpd.server_close()
    else:
        # порт занят — возможно, сервер уже работает
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nОстановлено.")


if __name__ == "__main__":
    main()
