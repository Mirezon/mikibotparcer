import asyncio
import hashlib
import html
import ipaddress
import json
import socket
import logging
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from urllib.parse import unquote
from collections import OrderedDict
from typing import Iterator, Optional

import aiohttp
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, ConversationHandler, MessageHandler, filters

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "30"))
DB_NAME = os.getenv("DB_NAME", "tracker.db")
WAIT_SOURCE = 1
WAIT_SEARCH = 2
GAMES_PER_PAGE = 5
searches: OrderedDict[str, str] = OrderedDict()

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # Request URLs contain BOT_TOKEN.
logger = logging.getLogger(__name__)


@dataclass
class GameInfo:
    title: str
    description: str = "Нет описания."
    version: str = "Не указана"
    developer: str = "Не указан"
    publisher: str = "Не указан"
    release_date: str = "Не указана"
    genres: str = "Не указаны"
    platforms: str = "Не указаны"
    requirements: str = "Не указаны"
    source_url: str = ""
    image_url: str = ""
    image_urls: list[str] = field(default_factory=list)


def now() -> str:
    return datetime.now().strftime("%d.%m.%Y %H:%M")


@contextmanager
def conn() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(DB_NAME)) as db, db:
        yield db


def init_db() -> None:
    with conn() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL,
            url TEXT NOT NULL, source_type TEXT NOT NULL, last_hash TEXT,
            last_check TEXT, metadata_json TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        names = {x[1] for x in db.execute("PRAGMA table_info(subscriptions)")}
        if "metadata_json" not in names:
            db.execute("ALTER TABLE subscriptions ADD COLUMN metadata_json TEXT")
        db.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            registered_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")


def subscriptions(user_id: Optional[int] = None) -> list[tuple]:
    query = "SELECT id,user_id,name,url,source_type,last_hash,last_check,metadata_json FROM subscriptions"
    args: tuple = () if user_id is None else (user_id,)
    if user_id is not None:
        query += " WHERE user_id=?"
    with conn() as db:
        return db.execute(query + " ORDER BY id DESC", args).fetchall()


def subscription_statistics() -> tuple[int, list[tuple[str, int]]]:
    with conn() as db:
        total = db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0]
        by_source = db.execute("SELECT source_type, COUNT(*) FROM subscriptions GROUP BY source_type ORDER BY COUNT(*) DESC, source_type").fetchall()
    return total, by_source


def get_subscription(sub_id: int) -> Optional[tuple]:
    with conn() as db:
        return db.execute("SELECT id,user_id,name,url,source_type,last_hash,last_check,metadata_json FROM subscriptions WHERE id=?", (sub_id,)).fetchone()


def save_new(user_id: int, kind: str, source: str, info: GameInfo, content: str) -> int:
    with conn() as db:
        cursor = db.execute("INSERT INTO subscriptions (user_id,name,url,source_type,last_hash,last_check,metadata_json) VALUES (?,?,?,?,?,?,?)", (user_id, info.title, source, kind, digest(content), now(), json.dumps(asdict(info))))
        return cursor.lastrowid


def update_sub(row: tuple, info: GameInfo, content: str) -> bool:
    with conn() as db:
        return db.execute(
            "UPDATE subscriptions SET name=?,last_hash=?,last_check=?,metadata_json=? "
            "WHERE id=? AND user_id=? AND url=? AND source_type=? AND last_hash IS ?",
            (info.title, digest(content), now(), json.dumps(asdict(info)), row[0], row[1], row[3], row[4], row[5]),
        ).rowcount > 0


def delete_sub(sub_id: int, user_id: int) -> bool:
    with conn() as db:
        return db.execute("DELETE FROM subscriptions WHERE id=? AND user_id=?", (sub_id, user_id)).rowcount > 0


def register_user(user_id: int, chat_id: int) -> None:
    with conn() as db:
        db.execute(
            "INSERT INTO users (user_id, chat_id) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id",
            (user_id, chat_id),
        )


def user_chats() -> list[int]:
    with conn() as db:
        return [row[0] for row in db.execute("SELECT DISTINCT chat_id FROM users")]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def styled_button(text: str, *, style: str, callback_data: Optional[str] = None, url: Optional[str] = None) -> InlineKeyboardButton:
    """Создаёт кнопку с цветом Bot API 9.4+ через совместимый api_kwargs."""
    kwargs = {"callback_data": callback_data, "url": url}
    return InlineKeyboardButton(text, api_kwargs={"style": style}, **kwargs)


def menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("Добавить игру", style="success", callback_data="add")],
        [InlineKeyboardButton("Общий каталог", callback_data="list"), InlineKeyboardButton("Проверить", callback_data="check")],
        [InlineKeyboardButton("Статистика", callback_data="stats")],
        [InlineKeyboardButton("Справка", callback_data="help")],
    ])


def statistics_text() -> str:
    total, by_source = subscription_statistics()
    source_names = {
        "steam": "Steam",
        "itch": "itch.io",
        "epic": "Epic Games",
        "rss": "RSS/Atom",
        "web": "Веб-страницы",
    }
    lines = ["Статистика каталога", "", f"Всего игр: {total}"]
    if by_source:
        lines.append("")
        lines.extend(f"{source_names.get(kind, kind)}: {count}" for kind, count in by_source)
    else:
        lines.extend(["", "Игры пока не добавлены."])
    return "\n".join(lines)


def sources_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Steam", callback_data="source:steam"), InlineKeyboardButton("itch.io", callback_data="source:itch")],
        [InlineKeyboardButton("Epic Games", callback_data="source:epic"), InlineKeyboardButton("RSS", callback_data="source:rss")],
        [InlineKeyboardButton("Веб-страница", callback_data="source:web")],
        [InlineKeyboardButton("Назад", callback_data="menu")],
    ])


def public_socket(addr_info):
    # Check the actual connection address, including redirects and IP literals.
    family, socktype, proto, _, address = addr_info
    ip = ipaddress.ip_address(address[0])
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped or ip
    if not ip.is_global or ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False):
        raise OSError("Non-public destination")
    return socket.socket(family, socktype, proto)


def source_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(socket_factory=public_socket),
                                 cookie_jar=aiohttp.DummyCookieJar())


async def get_url(session: aiohttp.ClientSession, url: str) -> Optional[str]:
    try:
        async with session.get(url, headers={"User-Agent": "GameUpdateTracker/1.0"}, timeout=aiohttp.ClientTimeout(total=20)) as response:
            if response.status != 200:
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(body) + len(chunk) > 5 * 1024 * 1024:
                    return None
                body.extend(chunk)
            return body.decode(response.charset or "utf-8", errors="replace")
    except (aiohttp.ClientError, asyncio.TimeoutError, LookupError, UnicodeError):
        return None


def clean(value: str, length: int = 800) -> str:
    value = BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True)
    value = re.sub(r"\s+", " ", value).strip()
    return value if len(value) <= length else value[:length - 3] + "..."


def first_text(soup: BeautifulSoup, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        element = soup.select_one(selector)
        if element:
            value = element.get("content") or element.get_text(" ", strip=True)
            if value:
                return clean(value)
    return ""


def json_ld_data(soup: BeautifulSoup) -> list[dict]:
    result = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or script.get_text())
        except (TypeError, json.JSONDecodeError):
            continue
        items = data if isinstance(data, list) else data.get("@graph", []) if isinstance(data, dict) else []
        if isinstance(data, dict) and not items:
            items = [data]
        result.extend(item for item in items if isinstance(item, dict))
    return result


def json_ld_value(data: list[dict], key: str) -> str:
    for item in data:
        value = item.get(key)
        if isinstance(value, dict):
            value = value.get("name") or value.get("url")
        if isinstance(value, list):
            value = ", ".join(str(x.get("name", x)) if isinstance(x, dict) else str(x) for x in value)
        if value:
            return clean(str(value))
    return ""


def table_value(soup: BeautifulSoup, label: str) -> str:
    for row in soup.select(".game_info_panel_widget tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) >= 2 and cells[0].get_text(" ", strip=True).casefold() == label.casefold():
            return clean(cells[1].get_text(" ", strip=True))
    return ""


def labeled_panel_value(soup: BeautifulSoup, labels: tuple[str, ...]) -> str:
    wanted = {label.casefold() for label in labels}
    for row in soup.select(".game_info_panel_widget tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) >= 2 and cells[0].get_text(" ", strip=True).casefold().rstrip(":") in wanted:
            value = clean(cells[1].get_text(" ", strip=True))
            if value:
                return value
    for label in soup.select(".game_info_panel_widget_label, .game_info_panel_widget .label"):
        if label.get_text(" ", strip=True).casefold().rstrip(":") not in wanted:
            continue
        parent = label.parent
        value = parent.get_text(" ", strip=True).replace(label.get_text(" ", strip=True), "", 1)
        if value:
            return clean(value)
    return ""


def format_release_date(value: str) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d.%m.%Y")
    except ValueError:
        return clean(value, 80)


def image_urls(soup: BeautifulSoup, image_meta=None) -> list[str]:
    urls = []
    if image_meta and image_meta.get("content"):
        urls.append(image_meta["content"])
    for image in soup.select(".formatted_description img, .game_description img, .user_formatted img, .screenshot img, .screenshots img"):
        url = image.get("src") or image.get("data-src")
        if url and url.startswith(("http://", "https://")):
            urls.append(url)
    return list(dict.fromkeys(urls))[:10]


def normalized_version(value: str) -> Optional[str]:
    """Возвращает только реально определённую версию для сравнения."""
    value = clean(value, 100)
    if not value or value.casefold() in {"не указана", "unknown", "n/a", "none", "-"}:
        return None
    return value.casefold()


def extract_version(*values: str) -> Optional[str]:
    """Ищет версию игры в заголовках, описании, devlog и RSS itch.io."""
    patterns = (
        r"\[(?:v|ver(?:sion)?|версия)\s*([0-9]+(?:[._-][0-9A-Za-z]+)*|[0-9]+[A-Za-z]+)\]",
        r"\b(?:v|ver(?:sion)?|версия)\s*[:.]?\s*([0-9]+(?:[._-][0-9A-Za-z]+)*|[0-9]+[A-Za-z]+)\b",
        r"\b(?:release|build|релиз|сборка)\s*[:.]?\s*v?\s*([0-9]+(?:[._-][0-9A-Za-z]+)*|[0-9]+[A-Za-z]+)\b",
        r"(?<![A-Za-z0-9])v([0-9]+(?:[._-][0-9A-Za-z]+)*|[0-9]+[A-Za-z]+)\b",
        r"\b(?:new|нов(?:ая|ый|ое))\s+([0-9]+(?:[._-][0-9A-Za-z]+)*|[0-9]+[A-Za-z]+)\s+(?:update|обновлени[ея])\b",
    )
    for value in values:
        if not value:
            continue
        text = BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1)
    return None


async def steam(session: aiohttp.ClientSession, app_id: str) -> tuple[GameInfo, str]:
    if not app_id.isdigit():
        raise ValueError("Steam AppID должен состоять из цифр.")
    raw = await get_url(session, f"https://store.steampowered.com/api/appdetails?appids={app_id}&l=russian")
    game = json.loads(raw or "{}").get(app_id, {})
    if not game.get("success"):
        raise ValueError("Игра с таким AppID не найдена в Steam.")
    data = game["data"]
    requirements = data.get("pc_requirements")
    minimum = clean(requirements.get("minimum")) if isinstance(requirements, dict) else ""
    info = GameInfo(
        title=data.get("name", f"Steam {app_id}"),
        description=BeautifulSoup(data.get("short_description", ""), "html.parser").get_text(" ", strip=True) or "Нет описания.",
        developer=", ".join(data.get("developers", [])) or "Не указан",
        publisher=", ".join(data.get("publishers", [])) or "Не указан",
        release_date=data.get("release_date", {}).get("date", "Не указана"),
        genres=", ".join(x["description"] for x in data.get("genres", [])) or "Не указаны",
        platforms=", ".join(x for x, enabled in data.get("platforms", {}).items() if enabled) or "Не указаны",
        requirements=minimum or "Не указаны",
        source_url=f"https://store.steampowered.com/app/{app_id}",
        image_url=data.get("header_image", ""),
    )
    news = await get_url(session, f"https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid={app_id}&count=3&maxlength=1000")
    if news:
        try:
            items = json.loads(news)["appnews"]["newsitems"]
            for item in items:
                version = extract_version(item.get("title"), item.get("contents"))
                if version:
                    info.version = version
                    break
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("Invalid Steam news for %s", app_id)
    return info, raw + (news or "")


async def webpage(session: aiohttp.ClientSession, url: str, kind: str) -> tuple[GameInfo, str]:
    if not re.match(r"^https?://", url):
        raise ValueError("Ссылка должна начинаться с http:// или https://.")
    page_raw = await get_url(session, url)
    if not page_raw:
        raise ValueError("Источник недоступен.")
    soup = BeautifulSoup(page_raw, "html.parser")
    structured = json_ld_data(soup)
    title = first_text(soup, ('meta[property="og:title"]', 'h1', 'title')) or url
    meta = soup.find("meta", attrs={"property": "og:description"}) or soup.find("meta", attrs={"name": "description"})
    image_meta = soup.find("meta", attrs={"property": "og:image"})
    full_description = first_text(soup, (".formatted_description", ".game_description", ".user_formatted"))
    description = (full_description if kind == "itch" else "") or (meta.get("content", "") if meta else "") or json_ld_value(structured, "description") or full_description
    developer = json_ld_value(structured, "author") or labeled_panel_value(soup, ("author", "developer", "разработчик"))
    publisher = json_ld_value(structured, "publisher") or labeled_panel_value(soup, ("publisher", "издатель"))
    release_date = format_release_date(json_ld_value(structured, "datePublished"))
    release_date = release_date or labeled_panel_value(soup, ("release date", "дата выхода", "released"))
    genres = json_ld_value(structured, "genre") or labeled_panel_value(soup, ("genre", "genres", "жанр", "жанры"))
    platforms = labeled_panel_value(soup, ("platform", "platforms", "платформа", "платформы"))
    if not platforms:
        platform_nodes = soup.select(".game_platform, .platforms a, .game_info_panel_widget .icon_label")
        platforms = ", ".join(clean(node.get_text(" ", strip=True), 60) for node in platform_nodes if node.get_text(strip=True))
    platforms = re.sub(r"\s+,", ",", platforms)
    requirements = first_text(soup, (".requirements", ".game_info_panel_widget.requirements", ".system_requirements"))
    if not requirements:
        requirements = labeled_panel_value(soup, ("system requirements", "requirements", "системные требования"))
    visible_text = soup.get_text(" ", strip=True)
    rss = await get_url(session, f"{url.rstrip('/')}/devlog.rss") if kind == "itch" else ""
    version = extract_version(title, description, visible_text, rss, page_raw)
    content = page_raw + (rss or "")
    pictures = image_urls(soup, image_meta)
    return GameInfo(
        title=clean(title, 120), description=clean(description) or "Нет описания.",
        version=version or "Не указана", developer=developer or "Не указан",
        publisher=publisher or "Не указан", release_date=release_date or "Не указана",
        genres=genres or "Не указаны", platforms=platforms or "Не указаны",
        requirements=requirements or "Не указаны", source_url=url,
        image_url=image_meta.get("content", "") if image_meta else "",
        image_urls=pictures,
    ), content


async def info_for(session: aiohttp.ClientSession, kind: str, source: str) -> tuple[GameInfo, str]:
    if kind == "steam":
        return await steam(session, source)
    if kind == "epic" and not source.startswith("http"):
        source = f"https://store.epicgames.com/ru/p/{source}"
    return await webpage(session, source, kind)


def row_info(row: tuple) -> GameInfo:
    try:
        return GameInfo(**json.loads(row[7] or "{}"))
    except (json.JSONDecodeError, TypeError):
        return GameInfo(title=row[2], source_url=row[3])


def card(info: GameInfo, status: str, checked: str) -> str:
    fields = [("Статус", status), ("Проверено", checked), ("Версия", info.version), ("Разработчик", info.developer), ("Издатель", info.publisher), ("Дата выхода", info.release_date), ("Жанры", info.genres), ("Платформы", info.platforms), ("Характеристики", info.requirements)]
    body = "\n".join(f"<b>{name}</b>: {html.escape(clean(value, 650 if name == 'Характеристики' else 200))}" for name, value in fields)
    return f"<b>{html.escape(clean(info.title, 120))}</b>\n<blockquote>{html.escape(clean(info.description, 700))}</blockquote>\n{body}\n\n<a href=\"{html.escape(info.source_url, quote=True)}\">Открыть источник</a>"


def card_keyboard(info: GameInfo, sub_id: Optional[int] = None, can_delete: bool = False) -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton("Открыть страницу игры", url=info.source_url)]]
    if sub_id is not None and can_delete:
        buttons.append([styled_button("Удалить", style="danger", callback_data=f"delete:{sub_id}")])
    buttons.append([InlineKeyboardButton("К общему списку", callback_data="list")])
    return InlineKeyboardMarkup(buttons)


def pictures_for(info: GameInfo) -> list[str]:
    return list(dict.fromkeys(info.image_urls or ([info.image_url] if info.image_url else [])))[:10]


async def send_pictures(send_media, info: GameInfo, chat_id: Optional[int] = None) -> None:
    pictures = pictures_for(info)
    if not pictures:
        return
    try:
        if len(pictures) == 1:
            args = (chat_id, pictures[0]) if chat_id is not None else (pictures[0],)
            await send_media(*args, caption=html.escape(clean(info.title, 200)), parse_mode="HTML")
        else:
            media = [InputMediaPhoto(media=url) for url in pictures]
            await send_media(chat_id, media) if chat_id is not None else await send_media(media)
    except Exception as error:
        logger.warning("Could not send game images: %s", error)


async def send_card(message, info: GameInfo, status: str, checked: str, keyboard: InlineKeyboardMarkup) -> None:
    text = card(info, status, checked)
    await send_pictures(message.reply_photo if len(pictures_for(info)) == 1 else message.reply_media_group, info)
    await message.reply_text(text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=keyboard)


async def send_notification(bot, chat_id: int, info: GameInfo, status: str) -> None:
    text = card(info, status, now())
    keyboard = card_keyboard(info)
    await send_pictures(bot.send_photo if len(pictures_for(info)) == 1 else bot.send_media_group, info, chat_id)
    await bot.send_message(chat_id, text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=keyboard)


def updates_summary(changes: list[tuple[int, str, str, str, str]]) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"Обновления игр за {now()}", ""]
    buttons = []
    for sub_id, title, previous_version, current_version, checked in changes:
        lines.append(
            f"<b>{html.escape(clean(title, 90))}</b>\n"
            f"Версия: {html.escape(clean(previous_version, 100))} → {html.escape(clean(current_version, 100))}\n"
            f"Дата: {html.escape(checked)}"
        )
        buttons.append([InlineKeyboardButton(clean(title, 45), callback_data=f"view:{sub_id}")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    register_user(update.effective_user.id, update.effective_chat.id)
    await update.message.reply_text("Панель отслеживания обновлений", reply_markup=menu())
    return ConversationHandler.END


async def show_list(query, user_id: int, page: int = 0, search: str = "") -> None:
    rows = subscriptions()
    search = clean(search, 40)
    if search:
        needle = search.casefold()
        ranked = [(SequenceMatcher(None, needle, row[2].casefold()).ratio(), row) for row in rows]
        rows = [row for score, row in sorted(ranked, key=lambda item: (needle not in item[1][2].casefold(), -item[0])) if needle in row[2].casefold() or score > 0.25]
    if not rows:
        text = "По вашему запросу ничего не найдено." if search else "Подписок пока нет."
        await query.edit_message_text(text, reply_markup=menu())
        return
    pages = (len(rows) + GAMES_PER_PAGE - 1) // GAMES_PER_PAGE
    page = max(0, min(page, pages - 1))
    current = rows[page * GAMES_PER_PAGE:(page + 1) * GAMES_PER_PAGE]
    buttons = [[InlineKeyboardButton(clean(row[2], 45), callback_data=f"view:{row[0]}")] for row in current]
    navigation = []
    # Telegram limits callback_data to 64 bytes, even for Unicode queries.
    key = ""
    if search and pages > 1:
        key = "@" + digest(search)[:24]
        searches[key] = search
        searches.move_to_end(key)
        if len(searches) > 512:
            searches.popitem(last=False)
    if page > 0:
        navigation.append(InlineKeyboardButton("Назад", callback_data=f"list:{page - 1}:{key}"))
    if page < pages - 1:
        navigation.append(InlineKeyboardButton("Вперёд", callback_data=f"list:{page + 1}:{key}"))
    if navigation:
        buttons.append(navigation)
    buttons.append([InlineKeyboardButton("Поиск", callback_data="search")])
    if search:
        buttons.append([InlineKeyboardButton("Сбросить поиск", callback_data="list")])
    buttons.append([InlineKeyboardButton("Главное меню", callback_data="menu")])
    caption = f"Общий каталог игр. Страница {page + 1}/{pages}."
    if search:
        caption += f" Запрос: {html.escape(search)}"
    await query.edit_message_text(caption, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")


async def show_card(query, sub_id: int, user_id: int) -> None:
    row = get_subscription(sub_id)
    if not row:
        await query.edit_message_text("Подписка не найдена.", reply_markup=menu())
        return
    info = row_info(row)
    keys = card_keyboard(info, sub_id, can_delete=row[1] == user_id)
    await query.edit_message_text("Карточка игры отправлена отдельным сообщением.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("К общему списку", callback_data="list")]]))
    await send_card(query.message, info, "Отслеживается", row[6] or "Ещё не проверялось", keys)


async def inspect(row: tuple, session: aiohttp.ClientSession) -> tuple[bool, str, str]:
    source, kind = row[3:5]
    previous_info = row_info(row)
    info, content = await info_for(session, kind, source)
    previous_version = normalized_version(previous_info.version)
    current_version = normalized_version(info.version)
    changed = bool(previous_version and current_version and previous_version != current_version)
    if previous_version and not current_version:
        info.version = previous_info.version
    saved = update_sub(row, info, content)
    return saved and changed, previous_info.version, info.version


async def check_and_notify(bot) -> int:
    changed_rows = await check_all()
    await send_changes(bot, changed_rows)
    return len(changed_rows)


check_lock = asyncio.Lock()


async def check_all() -> list[tuple[int, str, str, str, str]]:
    """Один общий проход: каждую игру проверяем один раз, затем рассылаем итог."""
    if check_lock.locked():
        return []
    changed_rows = []
    async with check_lock, source_session() as session:
        for row in subscriptions():
            try:
                changed, previous_version, current_version = await inspect(row, session)
                if changed:
                    changed_rows.append((row[0], row[2], previous_version, current_version, now()))
            except Exception as error:
                logger.warning("Check failed for %s: %s", row[0], error)
            await asyncio.sleep(0.3)
    return changed_rows


async def broadcast_summary(bot, text: str, keyboard: InlineKeyboardMarkup) -> None:
    """Рассылает одну сводку всем пользователям общего каталога."""
    for chat_id in user_chats():
        try:
            await bot.send_message(
                chat_id,
                text,
                parse_mode="HTML",
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        except Exception as error:
            logger.warning("Could not send update summary to %s: %s", chat_id, error)
        await asyncio.sleep(0.2)


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    register_user(update.effective_user.id, update.effective_chat.id)
    data = query.data
    if data == "menu":
        await query.edit_message_text("Панель отслеживания обновлений", reply_markup=menu())
    elif data == "add":
        await query.edit_message_text("Выберите источник.", reply_markup=sources_menu())
    elif data.startswith("source:"):
        kind = data.split(":", 1)[1]
        context.user_data["kind"] = kind
        prompts = {"steam": "Введите Steam AppID, например 730.", "epic": "Введите Epic slug или ссылку на игру.", "itch": "Введите ссылку на игру itch.io.", "rss": "Введите ссылку на RSS/Atom-ленту.", "web": "Введите ссылку на страницу."}
        await query.edit_message_text(prompts[kind], reply_markup=InlineKeyboardMarkup([[styled_button("Отмена", style="danger", callback_data="menu")]]))
        return WAIT_SOURCE
    elif data == "search":
        await query.edit_message_text("Введите часть названия игры.", reply_markup=InlineKeyboardMarkup([[styled_button("Отмена", style="danger", callback_data="list")]]))
        return WAIT_SEARCH
    elif data == "list":
        await show_list(query, update.effective_user.id)
    elif data.startswith("list:"):
        _, page, search = data.split(":", 2)
        if search.startswith("@"):
            if search not in searches:
                await query.edit_message_text("Поиск устарел. Повторите запрос.", reply_markup=menu())
                return ConversationHandler.END
            search = searches[search]
        else:
            search = unquote(search)
        await show_list(query, update.effective_user.id, int(page), search)
    elif data == "check":
        if check_lock.locked():
            await query.edit_message_text("Проверка уже выполняется.", reply_markup=menu())
            return ConversationHandler.END
        await query.edit_message_text("Выполняется проверка.")
        changed = await check_and_notify(context.bot)
        await query.edit_message_text(f"Проверка завершена. Обновлений: {changed}.", reply_markup=menu())
    elif data == "stats":
        await query.edit_message_text(statistics_text(), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Назад", callback_data="menu")]]))
    elif data.startswith("view:"):
        await show_card(query, int(data.split(":", 1)[1]), update.effective_user.id)
    elif data.startswith("delete:"):
        sub_id = int(data.split(":", 1)[1])
        if not delete_sub(sub_id, update.effective_user.id):
            await query.edit_message_text("Игра удалена или добавлена другим пользователем.", reply_markup=menu())
            return ConversationHandler.END
        await show_list(query, update.effective_user.id)
    elif data == "help":
        await query.edit_message_text("Добавьте игру через меню. Steam использует AppID из ссылки магазина. Для остальных источников вставьте ссылку. Бот показывает последнюю полученную карточку и уведомляет при изменении распознанной версии.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Назад", callback_data="menu")]]))
    return ConversationHandler.END


async def receive_source(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    register_user(update.effective_user.id, update.effective_chat.id)
    kind = context.user_data.pop("kind", None)
    if not kind:
        await update.message.reply_text("Добавление отменено.", reply_markup=menu())
        return ConversationHandler.END
    loading = await update.message.reply_text("Получаю информацию.")
    try:
        async with source_session() as session:
            info, content = await info_for(session, kind, update.message.text.strip())
        sub_id = save_new(update.effective_user.id, kind, update.message.text.strip(), info, content)
        await loading.delete()
        await send_card(update.message, info, "Добавлено в общий каталог", now(), card_keyboard(info, sub_id, can_delete=True))
    except (ValueError, json.JSONDecodeError) as error:
        await loading.edit_text(f"Не удалось добавить источник: {html.escape(str(error))}", reply_markup=menu())
    return ConversationHandler.END


async def receive_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    register_user(update.effective_user.id, update.effective_chat.id)
    search = update.message.text.strip()
    if not search:
        await update.message.reply_text("Введите хотя бы одну букву.")
        return WAIT_SEARCH
    class SearchMessage:
        def __init__(self, message):
            self.message = message

        async def edit_message_text(self, text, **kwargs):
            await self.message.reply_text(text, **kwargs)

    await show_list(SearchMessage(update.message), update.effective_user.id, search=search)
    return ConversationHandler.END


async def scheduled_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    await check_and_notify(context.bot)


async def send_changes(bot, changes):
    for offset in range(0, len(changes), 10):
        text, keyboard = updates_summary(changes[offset:offset + 10])
        await broadcast_summary(bot, text, keyboard)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в .env.")
    if CHECK_INTERVAL_MINUTES <= 0:
        raise RuntimeError("Интервал проверки должен быть положительным.")
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(ConversationHandler(
        entry_points=[CallbackQueryHandler(callback, pattern=r"^(add|source:.*|search)$")],
        states={
            WAIT_SOURCE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_source)],
            WAIT_SEARCH: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_search)],
        },
        fallbacks=[CommandHandler(["start", "menu"], start), CallbackQueryHandler(callback)],
    ))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", start))
    app.add_handler(CallbackQueryHandler(callback))
    app.job_queue.run_repeating(scheduled_check, interval=CHECK_INTERVAL_MINUTES * 60, first=15)
    app.run_polling()


if __name__ == "__main__":
    main()