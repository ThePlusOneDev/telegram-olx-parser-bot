import asyncio
import json
import logging
import os
import sys
import aiosqlite
from bs4 import BeautifulSoup, Tag
from playwright.async_api import async_playwright

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ==================== КОНФІГУРАЦІЯ ТА ЛОГУВАННЯ ====================
CONFIG_FILE: str = "config.json"
DB_PATH: str = "bot_database.db"

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


def load_config() -> dict:
    """Завантажує конфігурацію з локального файлу."""
    if not os.path.exists(CONFIG_FILE):
        return {"bot_token": "", "admin_ids": []}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"bot_token": "", "admin_ids": []}


def save_config(config: dict) -> None:
    """Зберігає конфігурацію у локальний файл."""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=4)


# ==================== РОБОТА З БАЗОЮ ДАНИХ (AIOSQLITE) ====================
async def init_db() -> None:
    """Ініціалізація бази даних, створення таблиць та безпечна міграція колонок."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                interval_minutes INTEGER DEFAULT 60,
                listing_limit INTEGER DEFAULT 7,
                active_status INTEGER DEFAULT 1
            )
        """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                url TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            )
        """
        )
        await db.commit()

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("PRAGMA table_info(users);") as cursor:
            columns = [row[1] for row in await cursor.fetchall()]

        if "listing_limit" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN listing_limit INTEGER DEFAULT 7;")
            await db.commit()
        if "interval_minutes" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN interval_minutes INTEGER DEFAULT 60;")
            await db.commit()
        if "active_status" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN active_status INTEGER DEFAULT 1;")
            await db.commit()


async def register_user(user_id: int, username: str) -> None:
    """Реєстрація або оновлення користувача в базі даних."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, interval_minutes, listing_limit, active_status)
            VALUES (?, ?, 60, 7, 1)
            ON CONFLICT(user_id) DO UPDATE SET username = ?
        """,
            (user_id, username, username),
        )
        await db.commit()


async def add_user_task(user_id: int, url: str) -> None:
    """Додавання сайту для моніторингу."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO tasks (user_id, url) VALUES (?, ?)", (user_id, url)
        )
        await db.commit()


async def get_user_tasks(user_id: int) -> list[tuple[int, str]]:
    """Отримання списку завдань користувача у форматі (id, url)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
                "SELECT id, url FROM tasks WHERE user_id = ?", (user_id,)
        ) as cursor:
            rows = await cursor.fetchall()
            return [(int(row[0]), str(row[1])) for row in rows]


async def delete_user_task(task_id: int, user_id: int) -> bool:
    """Безпечне видалення завдання за id та user_id."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "DELETE FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_user_settings(user_id: int) -> dict:
    """Отримання налаштувань користувача."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
                "SELECT interval_minutes, listing_limit FROM users WHERE user_id = ?",
                (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return {"interval": int(row[0] or 60), "limit": int(row[1] or 7)}
            return {"interval": 60, "limit": 7}


# ==================== ПАРСИНГ ПІДКАТЕГОРІЙ ТА ОГОЛОШЕНЬ ====================
FORBIDDEN_KEYWORDS: list[str] = [
    "браузер", "browser", "cloudflare", "захист", "access denied",
    "security", "checking", "перевірка", "вінтажні речі"
]
SERVICE_WORDS: list[str] = [
    "olx", "оголошення", "головна", "каталог", "вхід", "реєстрація",
    "профіль", "повідомлення", "додати", "обрані", "пошук", "оголошень"
]


def _extract_subcategories_from_html(html_content: str, base_url: str) -> list[dict[str, str]]:
    """Витягує список підкатегорій (посилань на категорії/розділи) із загальної сторінки."""
    soup = BeautifulSoup(html_content, "html.parser")
    results: list[dict[str, str]] = []

    a_tags = soup.find_all("a")
    for tag in a_tags:
        if not isinstance(tag, Tag):
            continue
        text: str = tag.get_text(strip=True)
        if not text:
            continue

        if 3 <= len(text) <= 45:
            text_lower = text.lower()
            if any(kw in text_lower for kw in FORBIDDEN_KEYWORDS) or any(sw in text_lower for sw in SERVICE_WORDS):
                continue

            raw_href = tag.get("href", "")
            href: str = str(raw_href[0]) if isinstance(raw_href, list) and raw_href else str(raw_href)

            if href:
                if href.startswith("/"):
                    parts = base_url.split("//")
                    domain = parts[0] + "//" + parts[1].split("/")[0] if len(parts) > 1 else "https://www.olx.ua"
                    href = domain + href
                elif not href.startswith("http"):
                    continue
            else:
                continue

            item = {"title": text, "url": href}
            if item not in results:
                results.append(item)

    return results[:15]


def _extract_listings_from_html(html_content: str, base_url: str) -> list[dict[str, str]]:
    """Витягує базові посилання та інформацію про оголошення з категорії."""
    soup = BeautifulSoup(html_content, "html.parser")
    results: list[dict[str, str]] = []

    a_tags = soup.find_all("a")
    for tag in a_tags:
        if not isinstance(tag, Tag):
            continue

        raw_href = tag.get("href", "")
        href: str = str(raw_href[0]) if isinstance(raw_href, list) and raw_href else str(raw_href)

        if not href or ("/d/" not in href and "obyavlenie" not in href and "target" not in href):
            heading_tag = tag.find(["h4", "h5", "h6", "p"])
            if not heading_tag:
                continue

        text: str = tag.get_text(strip=True)
        if not text or len(text) < 10:
            continue

        text_lower = text.lower()
        if any(kw in text_lower for kw in FORBIDDEN_KEYWORDS) or any(sw in text_lower for sw in SERVICE_WORDS):
            continue

        if href:
            if href.startswith("/"):
                parts = base_url.split("//")
                domain = parts[0] + "//" + parts[1].split("/")[0] if len(parts) > 1 else "https://www.olx.ua"
                href = domain + href
            elif not href.startswith("http"):
                continue
        else:
            continue

        item = {"title": text, "url": href}
        if item not in results:
            results.append(item)

    return results


async def parse_subcategories(url: str) -> list[dict[str, str]]:
    """Парсинг сторінки для пошуку підкатегорій через Playwright з блокуванням зайвих ресурсів."""
    logger.info(f"[Playwright] Збір підкатегорій для URL: {url}")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )

            await context.route("**/*.{png,jpg,jpeg,gif,svg,css,font,woff,woff2}", lambda route: route.abort())

            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            await page.wait_for_timeout(1000)

            html_content = await page.content()
            await browser.close()

            return _extract_subcategories_from_html(html_content, base_url=url)
    except Exception as e:
        logger.error(f"[Playwright] Помилка збору підкатегорій для {url}: {e}")
        return []


async def parse_detailed_listing(page, item_url: str) -> dict[str, str]:
    """Швидкий парсинг ціни та опису зі сторінки оголошення."""
    details = {"price": "Не вказано", "description": "Опис відсутній"}
    try:
        await page.goto(item_url, wait_until="domcontentloaded", timeout=10000)
        await page.wait_for_timeout(800)

        html = await page.content()
        soup = BeautifulSoup(html, "html.parser")

        # 1. Пошук ціни
        price_elem = soup.find(
            ["h3", "div", "p", "span"],
            class_=lambda x: x and any(c in x.lower() for c in ["price", "sum", "amount"])
        )
        if price_elem:
            p_text = price_elem.get_text(strip=True)
            if p_text and (any(char in p_text for char in ["грн", "₴", "$", "€"])):
                details["price"] = p_text

        if details["price"] == "Не вказано":
            currency_elem = soup.find(
                string=lambda text: text and any(sym in text for sym in ["грн", "₴"]) and len(text.strip()) < 25
            )
            if currency_elem:
                details["price"] = currency_elem.strip()

        # 2. Пошук опису
        desc_elem = soup.find(attrs={"data-cy": "ad_description"}) or soup.find(
            ["div", "span"],
            class_=lambda x: x and any(c in x.lower() for c in ["description", "text", "content", "body"])
        )

        desc_text = ""
        if desc_elem:
            desc_text = desc_elem.get_text(separator=" ", strip=True)

        if not desc_text or len(desc_text) < 15:
            potential_divs = soup.find_all(["div", "article", "section"])
            longest_text = ""
            for div in potential_divs:
                if div.find(["nav", "header", "footer"]):
                    continue
                text = div.get_text(separator=" ", strip=True)
                if len(text) > len(longest_text) and len(text) < 5000:
                    if len(text.split()) > 5:
                        longest_text = text
            if longest_text:
                desc_text = longest_text

        if desc_text and len(desc_text) > 5:
            clean_desc = " ".join(desc_text.split())
            details["description"] = (
                clean_desc[:350] + "..." if len(clean_desc) > 350 else clean_desc
            )

    except Exception as e:
        logger.error(f"Помилка при зборі деталей з оголошення {item_url}: {e}")

    return details


async def parse_listings_from_subcat(url: str, limit: int) -> list[dict[str, str]]:
    """Глибинний оптимізований парсинг оголошень із підкатегорії."""
    logger.info(f"[Playwright] Швидкий глибинний парсинг оголошень з підкатегорії: {url}")
    detailed_listings: list[dict[str, str]] = []
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )

            await context.route("**/*.{png,jpg,jpeg,gif,svg,css,font,woff,woff2}", lambda route: route.abort())

            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            await page.wait_for_timeout(1000)

            html_content = await page.content()
            base_listings = _extract_listings_from_html(html_content, base_url=url)[:limit]

            for item in base_listings:
                details = await parse_detailed_listing(page, item["url"])
                detailed_listings.append({
                    "title": item["title"],
                    "url": item["url"],
                    "price": details["price"],
                    "description": details["description"]
                })

            await browser.close()
            return detailed_listings
    except Exception as e:
        logger.error(f"[Playwright] Помилка швидкого глибинного парсингу для {url}: {e}")
        return []


# ==================== FSM СТАНИ ТА ІНЛАЙН-КЛАВІАТУРИ ====================
class ParserStates(StatesGroup):
    waiting_for_url = State()
    waiting_for_interval = State()
    waiting_for_limit = State()


def get_main_menu() -> InlineKeyboardMarkup:
    """Генерація головного меню з інлайн-кнопками."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📊 Інтерактивний звіт (Підкатегорії)", callback_data="menu_report"
                )
            ],
            [
                InlineKeyboardButton(
                    text="⚙️ Налаштування інтервалу",
                    callback_data="menu_interval",
                ),
                InlineKeyboardButton(
                    text="🔢 Ліміт оголошень",
                    callback_data="menu_limit",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔗 Додати сайт для парсингу",
                    callback_data="menu_add_site",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Видалити сайт", callback_data="menu_delete_site"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔔 Статус розсилки", callback_data="menu_status"
                )
            ],
        ]
    )


SUB_CACHE: dict[str, str] = {}

# ==================== ХЕНДЕРИ AIOGRAM ====================
router = Router()


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """Обробник команди /start."""
    config = load_config()
    admin_ids = config.get("admin_ids", [])
    user_id = message.from_user.id if message.from_user else 0

    if admin_ids and user_id not in admin_ids:
        await message.answer(
            "⛔ <b>Доступ заборонено.</b> Цей бот є приватним асистентом.",
            parse_mode="HTML",
        )
        return

    if message.from_user:
        await register_user(user_id, message.from_user.username or "")

    welcome_text = (
        f"<b>Привіт, {message.from_user.first_name if message.from_user else 'друже'}! 👋</b>\n\n"
        "Я ваш персональний бот із підтримкою швидкого парсингу та Playwright. "
        "Оберіть потрібну дію в меню:"
    )
    await message.answer(
        welcome_text, parse_mode="HTML", reply_markup=get_main_menu()
    )


@router.callback_query(F.data == "menu_report")
async def handle_get_report(callback: CallbackQuery) -> None:
    """Крок 1: Збирає збережені сайти користувача і пропонує обрати підкатегорію через інтерактивне меню."""
    user_id = callback.from_user.id
    tasks = await get_user_tasks(user_id)

    if not tasks:
        await callback.message.answer(
            "📂 У вас поки немає збережених сайтів. Додайте їх через меню.",
            reply_markup=get_main_menu(),
        )
        await callback.answer()
        return

    await callback.message.answer("⏳ Аналізую головну сторінку та збираю список доступних підкатегорій...")

    _, base_url = tasks[0]
    subcategories = await parse_subcategories(base_url)

    if not subcategories:
        await callback.message.answer(
            "❌ Не вдалося знайти підкатегорії на цьому сайті. Спробуйте іншу адресу.",
            reply_markup=get_main_menu(),
        )
        await callback.answer()
        return

    keyboard_buttons = []
    for idx, sub in enumerate(subcategories):
        cache_key = f"{user_id}_{idx}"
        SUB_CACHE[cache_key] = sub["url"]
        title = sub["title"] if len(sub["title"]) <= 35 else sub["title"][:32] + "..."
        keyboard_buttons.append([
            InlineKeyboardButton(text=f"📂 {title}", callback_data=f"subcat_{user_id}_{idx}")
        ])

    keyboard_buttons.append([
        InlineKeyboardButton(text="⬅️ Головне меню", callback_data="menu_back")
    ])

    markup = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    await callback.message.answer(
        f"🌐 <b>Сайт:</b> <code>{base_url}</code>\n\n"
        "👇 <b>Оберіть підкатегорію для глибинного парсингу оголошень:</b>",
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True
    )
    await callback.answer()


@router.callback_query(F.data.startswith("subcat_"))
async def handle_subcategory_click(callback: CallbackQuery) -> None:
    """Крок 3: Користувач тисне на підкатегорію -> бот швидко парсить її і видає топ оголошень з деталями."""
    user_id = callback.from_user.id
    data_parts = (callback.data or "").split("_")
    if len(data_parts) < 3:
        await callback.answer("⚠️ Помилка обробки запиту.", show_alert=True)
        return

    target_user_id = int(data_parts[1])
    idx = int(data_parts[2])
    cache_key = f"{target_user_id}_{idx}"

    sub_url = SUB_CACHE.get(cache_key)

    if not sub_url:
        await callback.message.answer(
            "⚠️ Термін дії сесії кнопок минув. Будь ласка, отримайте звіт заново.",
            reply_markup=get_main_menu()
        )
        await callback.answer()
        return

    settings = await get_user_settings(user_id)
    limit = settings["limit"]

    await callback.message.answer(f"⏳ Швидкий збір інформації по топ-{limit} оголошеннях (ціни та опис)...")

    listings = await parse_listings_from_subcat(sub_url, limit)

    await callback.message.answer(
        f"<b>🎯 Результати швидкого парсингу (Топ-{limit}):</b>\n🔗 <b>Підкатегорія:</b> <code>{sub_url}</code>",
        parse_mode="HTML",
        disable_web_page_preview=True
    )

    if listings:
        for idx_l, item in enumerate(listings, 1):
            item_description = item["description"].removeprefix("Опис").strip()
            formatted_msg = (
                f"{idx_l}. <b><a href='{item['url']}'>{item['title']}</a></b>\n"
                f"💰 <b>Ціна:</b> {item['price']}\n"
                f"📝 <b>Опис:</b> {item_description}\n"
            )
            await callback.message.answer(formatted_msg, parse_mode="HTML", disable_web_page_preview=True)
    else:
        await callback.message.answer("❌ Не вдалося знайти свіжі оголошення у цій підкатегорії.")

    await callback.message.answer("Оберіть подальшу дію:", reply_markup=get_main_menu())
    await callback.answer()


@router.callback_query(F.data == "menu_add_site")
async def handle_add_site_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Запит URL для додавання."""
    await state.set_state(ParserStates.waiting_for_url)
    await callback.message.answer(
        "🔗 Введіть повну URL-адресу сайту (категорії) для парсингу (наприклад, <code>https://www.olx.ua/...</code>):",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(ParserStates.waiting_for_url)
async def process_site_url(message: Message, state: FSMContext) -> None:
    """Збереження сайту в базу даних."""
    url = message.text.strip() if message.text else ""
    if not url.startswith("http"):
        await message.answer(
            "⚠️ Некоректний формат URL. Адреса має починатися з <code>http://</code> або <code>https://</code>. Спробуйте ще раз:",
            parse_mode="HTML",
        )
        return

    user_id = message.from_user.id
    await add_user_task(user_id, url)
    await state.clear()

    await message.answer(
        f"✅ <b>Сайт успішно додано!</b>\n\nURL: <code>{url}</code>",
        parse_mode="HTML",
        reply_markup=get_main_menu(),
    )


@router.callback_query(F.data == "menu_delete_site")
async def handle_delete_site_menu(callback: CallbackQuery) -> None:
    """Виведення списку сайтів для видалення."""
    user_id = callback.from_user.id
    tasks = await get_user_tasks(user_id)

    if not tasks:
        await callback.message.answer(
            "📂 У вас немає збережених сайтів для видалення.",
            reply_markup=get_main_menu(),
        )
        await callback.answer()
        return

    keyboard_buttons = []
    for task_id, url in tasks:
        display_url = url if len(url) <= 35 else url[:32] + "..."
        keyboard_buttons.append([
            InlineKeyboardButton(
                text=f"❌ {display_url}", callback_data=f"del_site_{task_id}"
            )
        ])

    keyboard_buttons.append([
        InlineKeyboardButton(text="⬅️ Головне меню", callback_data="menu_back")
    ])

    markup = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    await callback.message.edit_text(
        "🗑 <b>Виберіть сайт, який потрібно видалити:</b>",
        parse_mode="HTML",
        reply_markup=markup,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("del_site_"))
async def process_delete_site(callback: CallbackQuery) -> None:
    """Обробка видалення сайту."""
    user_id = callback.from_user.id
    try:
        task_id = int((callback.data or "").split("_")[2])
    except (IndexError, ValueError):
        await callback.answer("⚠️ Помилка обробки запиту.", show_alert=True)
        return

    success = await delete_user_task(task_id, user_id)

    if success:
        await callback.answer("✅ Сайт успішно видалено!", show_alert=True)
    else:
        await callback.answer("⚠️ Сайт не знайдено.", show_alert=True)

    tasks = await get_user_tasks(user_id)
    if not tasks:
        await callback.message.edit_text(
            "📂 Усі сайти було видалено.",
            parse_mode="HTML",
            reply_markup=get_main_menu(),
        )
        return

    keyboard_buttons = []
    for t_id, url in tasks:
        display_url = url if len(url) <= 35 else url[:32] + "..."
        keyboard_buttons.append([
            InlineKeyboardButton(
                text=f"❌ {display_url}", callback_data=f"del_site_{t_id}"
            )
        ])
    keyboard_buttons.append([
        InlineKeyboardButton(text="⬅️ Головне меню", callback_data="menu_back")
    ])

    markup = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    await callback.message.edit_text(
        "🗑 <b>Виберіть сайт, який потрібно видалити:</b>",
        parse_mode="HTML",
        reply_markup=markup,
    )


@router.callback_query(F.data == "menu_back")
async def handle_menu_back(callback: CallbackQuery) -> None:
    """Повернення до головного меню."""
    await callback.message.edit_text(
        "<b>Головне меню:</b>\n\nСкористайтеся кнопками нижче для керування:",
        parse_mode="HTML",
        reply_markup=get_main_menu(),
    )
    await callback.answer()


@router.callback_query(F.data == "menu_interval")
async def handle_interval_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Запит нового інтервалу."""
    await state.set_state(ParserStates.waiting_for_interval)
    await callback.message.answer(
        "⚙️ Введіть новий інтервал перевірки у хвилинах (наприклад, <code>30</code>):",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(ParserStates.waiting_for_interval)
async def process_interval(message: Message, state: FSMContext) -> None:
    """Збереження нового інтервалу."""
    try:
        interval = int(message.text.strip()) if message.text else 0
        if interval <= 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ Будь ласка, введіть ціле позитивне число (хвилини):")
        return

    user_id = message.from_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET interval_minutes = ? WHERE user_id = ?",
            (interval, user_id),
        )
        await db.commit()

    await state.clear()
    await message.answer(
        f"✅ <b>Інтервал успішно змінено!</b> Новий інтервал: <b>{interval} хв.</b>",
        parse_mode="HTML",
        reply_markup=get_main_menu(),
    )


@router.callback_query(F.data == "menu_limit")
async def handle_limit_menu(callback: CallbackQuery) -> None:
    """Меню вибору ліміту оголошень."""
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="5", callback_data="set_limit_5"),
                InlineKeyboardButton(text="10", callback_data="set_limit_10"),
                InlineKeyboardButton(text="15", callback_data="set_limit_15"),
            ],
            [
                InlineKeyboardButton(text="✍️ Ввести своє число", callback_data="set_limit_custom")
            ],
            [
                InlineKeyboardButton(text="⬅️ Головне меню", callback_data="menu_back")
            ]
        ]
    )
    await callback.message.edit_text(
        "🔢 <b>Виберіть бажану кількість оголошень за раз:</b>",
        parse_mode="HTML",
        reply_markup=markup,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("set_limit_"))
async def process_preset_limit(callback: CallbackQuery, state: FSMContext) -> None:
    """Обробка пресету або запит кастомного ліміту."""
    action = (callback.data or "").split("_")[2]
    user_id = callback.from_user.id

    if action == "custom":
        await state.set_state(ParserStates.waiting_for_limit)
        await callback.message.answer(
            "✍️ Введіть бажану кількість оголошень (ціле число від 1 до 50):",
            parse_mode="HTML",
        )
        await callback.answer()
        return

    try:
        limit = int(action)
    except ValueError:
        await callback.answer("⚠️ Помилка обробки.", show_alert=True)
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET listing_limit = ? WHERE user_id = ?",
            (limit, user_id),
        )
        await db.commit()

    await callback.message.edit_text(
        f"✅ <b>Ліміт успішно змінено!</b> Тепер бот надсилатиме до <b>{limit}</b> оголошень.",
        parse_mode="HTML",
        reply_markup=get_main_menu(),
    )
    await callback.answer()


@router.message(ParserStates.waiting_for_limit)
async def process_custom_limit(message: Message, state: FSMContext) -> None:
    """Збереження кастомного ліміту."""
    try:
        limit = int(message.text.strip()) if message.text else 0
        if not (1 <= limit <= 50):
            raise ValueError
    except ValueError:
        await message.answer("⚠️ Будь ласка, введіть ціле число від 1 до 50:")
        return

    user_id = message.from_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET listing_limit = ? WHERE user_id = ?",
            (limit, user_id),
        )
        await db.commit()

    await state.clear()
    await message.answer(
        f"✅ <b>Ліміт успішно змінено!</b> Новий ліміт: <b>{limit} оголошень.</b>",
        parse_mode="HTML",
        reply_markup=get_main_menu(),
    )


@router.callback_query(F.data == "menu_status")
async def handle_status(callback: CallbackQuery) -> None:
    """Виведення статусу та налаштувань."""
    user_id = callback.from_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
                "SELECT interval_minutes, listing_limit, active_status FROM users WHERE user_id = ?",
                (user_id,),
        ) as cursor:
            user_data = await cursor.fetchone()

    interval = int(user_data[0]) if user_data and user_data[0] is not None else 60
    limit = int(user_data[1]) if user_data and user_data[1] is not None else 7
    tasks = await get_user_tasks(user_id)
    urls = [url for _, url in tasks]

    status_text = (
        "<b>🔔 Статус вашої розсилки:</b>\n\n"
        f"⏱ Інтервал перевірки: <b>{interval} хв.</b>\n"
        f"🔢 Ліміт оголошень: <b>{limit}</b>\n"
        f"📌 Кількість відстежуваних сайтів: <b>{len(urls)}</b>\n\n"
        "<b>Ваші сайти:</b>\n"
    )
    if urls:
        for u in urls:
            status_text += f"• <code>{u}</code>\n"
    else:
        status_text += "• <i>Список порожній</i>\n"

    await callback.message.answer(
        status_text, parse_mode="HTML", reply_markup=get_main_menu()
    )
    await callback.answer()


# ==================== ПЛАНУВАЛЬНИК (APSCHEULER) ====================
async def scheduled_parsing_job(bot_instance: Bot) -> None:
    """Фонова задача для автоматичного сповіщення з деталями."""
    logger.info("Запуск фонової задачі парсингу за розкладом...")

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
                """
                SELECT DISTINCT t.user_id, u.listing_limit FROM tasks t
                JOIN users u ON t.user_id = u.user_id
                WHERE u.active_status = 1
            """
        ) as cursor:
            active_users = await cursor.fetchall()

    for row in active_users:
        user_id = int(row[0])
        limit_val = row[1]
        tasks = await get_user_tasks(user_id)
        if not tasks:
            continue
        effective_limit = int(limit_val) if limit_val is not None else 7

        for _, url in tasks:
            try:
                listings = await parse_listings_from_subcat(url, effective_limit)
                if listings:
                    await bot_instance.send_message(
                        user_id,
                        f"<b>🔔 Автоматичний звіт моніторингу (Топ-{effective_limit}):</b>\n🌐 <b>Сайт:</b> <code>{url}</code>",
                        parse_mode="HTML",
                        disable_web_page_preview=True
                    )
                    for idx, item in enumerate(listings, 1):
                        item_description = item["description"].removeprefix("Опис").strip()
                        report_item = (
                            f"{idx}. <b><a href='{item['url']}'>{item['title']}</a></b>\n"
                            f"💰 <b>Ціна:</b> {item['price']}\n"
                            f"📝 <b>Опис:</b> {item_description}\n"
                        )
                        await bot_instance.send_message(user_id, report_item, parse_mode="HTML",
                                                        disable_web_page_preview=True)
            except Exception as e:
                logger.error(f"Помилка надсилання автоматичного звіту користувачу {user_id}: {e}")


# ==================== ЗАПУСК БОТА ====================
async def start_telegram_bot() -> None:
    """Асинхронний запуск бота та планувальника."""
    config = load_config()
    token = str(config.get("bot_token", "")).strip()

    if not token:
        print("\n[ПОМИЛКА] Bot Token не знайдено! Налаштуйте його через консольне меню.")
        return

    await init_db()
    logger.info("Базу даних успішно ініціалізовано.")

    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(router)

    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        scheduled_parsing_job,
        "interval",
        minutes=60,
        id="parsing_job",
        args=[bot],
    )
    scheduler.start()
    logger.info("Планувальник APScheduler запущено.")

    print("\n[ІНФО] Бот успішно запущено та працює в фоновому режимі (натисніть Ctrl+C для зупинки).")
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown()
        await bot.session.close()


# ==================== ІНТЕРАКТИВНЕ КОНСОЛЬНЕ МЕНЮ ====================
def cli_menu() -> None:
    """Інтерактивне консольне меню керування при старті."""
    while True:
        config = load_config()
        token_status = (
            "✅ Налаштовано"
            if config.get("bot_token")
            else "❌ Не налаштовано"
        )
        admin_count = len(config.get("admin_ids", []))

        print(f"\n{'=' * 50}")
        print("КОНСОЛЬНЕ МЕНЮ КЕРУВАННЯ ТЕЛЕГРАМ-ПАРСЕРОМ")
        print(f"{'=' * 50}")
        print(f"Статус токена: {token_status}")
        print(f"Дозволених адміністраторів: {admin_count}")
        print(f"{'=' * 50}")
        print("1. Запустити бота")
        print("2. Налаштувати / Змінити Bot Token")
        print("3. Керування адміністраторами (ID)")
        print("4. Вийти з програми")
        print(f"{'=' * 50}")

        choice = input("Оберіть пункт меню (1-4): ").strip()

        if choice == "1":
            if not config.get("bot_token"):
                print("\n[ПОМИЛКА] Спочатку введіть Bot Token (пункт 2 у меню).")
                continue
            print("\n[ІНФО] Ініціалізація запуску бота...")
            try:
                asyncio.run(start_telegram_bot())
            except KeyboardInterrupt:
                print("\n[ІНФО] Роботу бота зупинено. Повернення в меню...")
        elif choice == "2":
            new_token = input("\nВведіть новий Telegram Bot Token: ").strip()
            if new_token:
                config["bot_token"] = new_token
                save_config(config)
                print("[УСПІХ] Токен успішно збережено!")
            else:
                print("[ПОМИЛКА] Токен не може бути порожнім.")
        elif choice == "3":
            while True:
                print(f"\n{'-' * 30}")
                print("КЕРУВАННЯ АДМІНІСТРАТОРАМИ")
                print(f"Поточні ID: {config.get('admin_ids', [])}")
                print(f"{'-' * 30}")
                print("1. Додати адміністратора за ID")
                print("2. Видалити адміністратора за ID")
                print("3. Повернутися до головного меню")
                print(f"{'-' * 30}")

                sub_choice = input("Оберіть дію (1-3): ").strip()
                if sub_choice == "1":
                    try:
                        admin_id = int(
                            input("Введіть Telegram ID (ціле число): ").strip()
                        )
                        if "admin_ids" not in config:
                            config["admin_ids"] = []
                        if admin_id not in config["admin_ids"]:
                            config["admin_ids"].append(admin_id)
                            save_config(config)
                            print("[УСПІХ] Адміністратора додано.")
                        else:
                            print("[ІНФО] Цей ID вже є в списку.")
                    except ValueError:
                        print("[ПОМИЛКА] ID має бути числом.")
                elif sub_choice == "2":
                    try:
                        admin_id = int(
                            input("Введіть Telegram ID для видалення: ").strip()
                        )
                        if (
                                "admin_ids" in config
                                and admin_id in config["admin_ids"]
                        ):
                            config["admin_ids"].remove(admin_id)
                            save_config(config)
                            print("[УСПІХ] Адміністратора видалено.")
                        else:
                            print("[ПОМИЛКА] Такий ID не знайдено.")
                    except ValueError:
                        print("[ПОМИЛКА] Введіть коректне число.")
                elif sub_choice == "3":
                    break
                else:
                    print("[ПОМИЛКА] Невірний вибір.")
        elif choice == "4":
            print("\nРоботу програми завершено. До побачення!")
            sys.exit(0)
        else:
            print("[ПОМИЛКА] Невірний вибір. Введіть число від 1 до 4.")


if __name__ == "__main__":
    try:
        cli_menu()
    except KeyboardInterrupt:
        print("\nПрограму екстрено зупинено користувачем.")