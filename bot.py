import asyncio
import datetime
import html
import time

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import ADMIN_IDS, BOT_TOKEN, MAX_USER_LIMIT_PER_RUN
from db import (
    get_all_user_ids,
    get_recent_users,
    get_setting,
    get_user_access_info,
    get_user_profile,
    grant_access,
    init_db,
    record_scan_stats,
    register_user,
    revoke_access,
    set_default_only_unique,
    set_setting,
)
from parser_worker import SESSION_LOCK, run_parser_task, validate_target_chat

dp = Dispatcher()
MAX_MSG_LEN = 3800
DEFAULT_PRICE_TEXT = "1 GRAM или 75 ⭐"
DEFAULT_WALLET_TEXT = "Кошелёк не указан (задай в админ-панели)"
DEFAULT_RATES_TEXT = "1 день / 7 дней / 30 дней / Навсегда — уточняй у админа"

# Печать Дрейн-Заглушки: имитация раздела без реального вредоносного функционала
DRAIN_LINK_KEY = "drain_link_stub"
DEFAULT_DRAIN_LINK_STUB = "Дрейн ссылка пока не выдаётся (демо-режим раздела в SCAM PACK)."

OFFER_KEY = "scam_offer_text"
DEFAULT_OFFER_TEXT = "Скам оффер пока не задан. Укажи текст в админ-панели."

MODULES_KEY = "scam_pack_modules"
DEFAULT_MODULES_TEXT = (
    "▸ Парсер целей по подаркам и NFT\n"
    "▸ Дрейн ссылка и скам оффер\n"
    "▸ Покупка доступа и проверка оплат"
)

MAX_SCAN_DEPTH = 5000

# Активные задачи парсинга: user_id -> asyncio.Event (сигнал остановки)
ACTIVE_CANCEL_EVENTS: dict[int, asyncio.Event] = {}


class ParseWizard(StatesGroup):
    waiting_chat = State()
    waiting_max_users = State()
    waiting_scan_depth = State()
    waiting_gift_type = State()
    waiting_gift_cap = State()


class AdminWizard(StatesGroup):
    waiting_grant_user_id = State()
    waiting_grant_duration = State()
    waiting_revoke_user_id = State()
    waiting_admin_contact = State()
    waiting_access_price = State()
    waiting_wallet = State()
    waiting_rates = State()
    waiting_drain_stub = State()
    waiting_offer = State()
    waiting_modules = State()
    waiting_broadcast_text = State()


def _format_gift_range_label(min_gifts: int, max_gifts: int | None) -> str:
    if max_gifts is None:
        return "Любое (от 1)"
    if min_gifts > 1 and min_gifts != max_gifts:
        return f"{min_gifts}-{max_gifts} шт."
    return f"До {max_gifts} шт."


# --- ПРОГРЕСС-БАР ---
def _make_progress_bar(current: int, total: int, length: int = 10) -> str:
    if total <= 0:
        return "▱" * length
    ratio = max(0.0, min(1.0, current / total))
    filled = int(round(ratio * length))
    return ("▰" * filled) + ("▱" * (length - filled))


def _render_progress_text(
    chat_display: str,
    max_users: int,
    max_scan: int,
    only_unique: bool,
    min_gifts: int,
    max_gifts: int | None,
    checked: int,
    found_cnt: int,
    stage: str,
    in_queue: bool,
) -> str:
    bar = _make_progress_bar(checked, max_scan, length=10)
    pct = int(min(100, round((checked / max_scan) * 100))) if max_scan > 0 else 0
    mode_label = "<code>Только NFT</code>" if only_unique else "<code>Все подарки</code>"
    range_label = f"<code>{html.escape(_format_gift_range_label(min_gifts, max_gifts))}</code>"
    queue_line = "\n⏳ Очередь: <code>ожидание слота</code>" if in_queue else ""

    return (
        f"⚡ <b>SCAM PACK · ПОИСК В ПРОЦЕССЕ</b>\n"
        f"<blockquote>"
        f"💬 Чат: <code>{html.escape(chat_display)}</code>\n"
        f"🎯 Найдено: <code>{found_cnt}/{max_users}</code>\n"
        f"🔍 Проверено: <code>{checked}/{max_scan}</code> (<code>{pct}%</code>)\n"
        f"💎 Тип: {mode_label}\n"
        f"🔢 Подарков: {range_label}\n"
        f"🛰 Этап: <code>{html.escape(stage)}</code>{queue_line}\n"
        f"<code>{bar}</code>"
        f"</blockquote>"
    )


def stop_parse_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏹ Остановить парсинг", callback_data="parse:stop")]
        ]
    )


# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
async def get_admin_contact_html() -> str:
    raw = (await get_setting("admin_contact", "")).strip()
    if raw:
        cleaned = raw.lstrip("@")
        if raw.startswith("http://") or raw.startswith("https://") or raw.startswith("t.me/"):
            href = raw if raw.startswith("http") else f"https://{raw}"
            return f"<a href=\"{html.escape(href)}\">{html.escape(raw)}</a>"
        return f"@{html.escape(cleaned)}"

    first_admin = next(iter(ADMIN_IDS), None)
    if first_admin is not None:
        return f"<a href=\"tg://user?id={first_admin}\">Администратор</a> (<code>{first_admin}</code>)"
    return "не указан"


async def get_price_html() -> str:
    raw = (await get_setting("access_price", DEFAULT_PRICE_TEXT)).strip()
    return f"<code>{html.escape(raw or DEFAULT_PRICE_TEXT)}</code>"


async def get_wallet_html() -> str:
    raw = (await get_setting("payment_wallet", DEFAULT_WALLET_TEXT)).strip()
    return f"<code>{html.escape(raw or DEFAULT_WALLET_TEXT)}</code>"


async def get_rates_html() -> str:
    raw = (await get_setting("payment_rates", DEFAULT_RATES_TEXT)).strip()
    return html.escape(raw or DEFAULT_RATES_TEXT)


async def get_drain_link_html() -> str:
    raw = (await get_setting(DRAIN_LINK_KEY, DEFAULT_DRAIN_LINK_STUB)).strip()
    return html.escape(raw or DEFAULT_DRAIN_LINK_STUB)


async def get_offer_html() -> str:
    raw = (await get_setting(OFFER_KEY, DEFAULT_OFFER_TEXT)).strip()
    return html.escape(raw or DEFAULT_OFFER_TEXT)


async def get_modules_html() -> str:
    raw = (await get_setting(MODULES_KEY, "")).strip()
    if not raw:
        return html.escape(DEFAULT_MODULES_TEXT).replace("\n", "\n")
    lines = [f"▸ {html.escape(line.lstrip('▸•- ').strip())}" for line in raw.splitlines() if line.strip()]
    return "\n".join(lines) if lines else html.escape(DEFAULT_MODULES_TEXT)


async def show_screen(
    call: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
) -> None:
    msg = call.message
    if msg is None:
        return
    if getattr(msg, "text", None):
        try:
            await msg.edit_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )
            return
        except Exception:
            pass
    await msg.answer(
        text=text,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
        disable_web_page_preview=True,
    )


async def format_access_status(user_id: int) -> tuple[bool, str]:
    if user_id in ADMIN_IDS:
        return True, "👑 Администратор"

    allowed, access_until = await get_user_access_info(user_id)
    if not allowed:
        if access_until > 0:
            return False, "⌛ Срок истёк"
        return False, "🔒 Нет доступа"

    if access_until == -1:
        return True, "♾ Навсегда"

    dt = datetime.datetime.fromtimestamp(access_until).strftime("%d.%m.%Y %H:%M")
    return True, f"✅ До <code>{dt}</code>"


def _format_user_block(idx: int, item: dict) -> str:
    uid = item.get("user_id")
    username = item.get("username")
    first_name = html.escape(item.get("first_name") or "")
    last_name = html.escape(item.get("last_name") or "")
    full_name = " ".join(part for part in (first_name, last_name) if part).strip() or "Без имени"

    contact_part = (
        f"@{html.escape(username)} · <a href=\"tg://user?id={uid}\">{full_name}</a>"
        if username
        else f"<a href=\"tg://user?id={uid}\">{full_name}</a>"
    )

    gifts = item.get("gifts", [])
    gifts_count = item.get("gifts_count", len(gifts))

    gift_lines: list[str] = []
    for g_idx, gift in enumerate(gifts, start=1):
        url = gift.get("url")
        title = html.escape(gift.get("title") or "Gift")
        num = gift.get("num")
        label = f"NFT #{g_idx}" if gift.get("is_unique_nft") else f"Gift #{g_idx}"
        if num is not None:
            label += f" №{num}"
        if url:
            gift_lines.append(f"  ▸ <a href=\"{html.escape(url)}\">{label}</a> — <code>{title}</code>")
        else:
            gift_lines.append(f"  ▸ <b>{label}</b> — <code>{title}</code>")

    gifts_block = "\n".join(gift_lines) if gift_lines else "  ▸ <i>Подарки скрыты</i>"

    return (
        f"<b>#{idx} · {contact_part}</b>\n"
        f"<blockquote>"
        f"🆔 Связь: <code>{uid}</code>\n"
        f"🎁 Подарков: <code>{gifts_count}</code>\n"
        f"{gifts_block}"
        f"</blockquote>"
    )


def build_result_messages(chat_display: str, result_payload: dict) -> list[str]:
    users = result_payload.get("users", [])
    checked = result_payload.get("checked_count", 0)
    stopped = bool(result_payload.get("stopped", False))
    total_gifts = sum(u.get("gifts_count", 0) for u in users)

    status_line = "\n🛑 Статус: <code>остановлено пользователем</code>" if stopped else ""
    title = "🛑 <b>SCAM PACK · ОТЧЁТ (ОСТАНОВЛЕНО)</b>" if stopped else "🎯 <b>SCAM PACK · ОТЧЁТ ПАРСЕРА</b>"

    header = (
        f"{title}\n"
        f"<blockquote>"
        f"💬 Чат: <code>{html.escape(chat_display)}</code>\n"
        f"🔍 Проверено: <code>{checked}</code>\n"
        f"👥 Найдено: <code>{len(users)}</code>\n"
        f"💎 Подарков: <code>{total_gifts}</code>{status_line}"
        f"</blockquote>"
    )

    if not users:
        note = (
            "Парсинг остановлен до того, как нашлись пользователи с подарками."
            if stopped
            else "Подходящих владельцев подарков в проверенной выборке не найдено.\nПопробуй увеличить глубину, поменять лимит «ДО» или выбрать активный чат."
        )
        return [f"{header}\n\n<blockquote>{note}</blockquote>"]

    chunks: list[str] = []
    current = header

    for idx, user_item in enumerate(users, start=1):
        block = _format_user_block(idx, user_item)
        candidate = f"{current}\n\n{block}"
        if len(candidate) > MAX_MSG_LEN:
            chunks.append(current)
            current = f"<b>📄 Продолжение отчёта</b>\n\n{block}"
        else:
            current = candidate

    chunks.append(current)
    return chunks


# --- КЛАВИАТУРЫ ---
def main_menu_kb(is_admin: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🚀 Запустить парсер", callback_data="parse:start")],
        [
            InlineKeyboardButton(text="🔗 Дрейн ссылка", callback_data="user:drain_link"),
            InlineKeyboardButton(text="💬 Скам оффер", callback_data="user:offer"),
        ],
        [
            InlineKeyboardButton(text="💳 Покупка", callback_data="user:buy"),
            InlineKeyboardButton(text="👤 Профиль", callback_data="user:profile"),
        ],
        [
            InlineKeyboardButton(text="⚙️ Настройки", callback_data="user:settings"),
            InlineKeyboardButton(text="📖 Инфо", callback_data="user:info"),
        ],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def buy_screen_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Я оплатил", callback_data="buy:paid")],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="nav:home")],
        ]
    )


def admin_payment_kb(target_uid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ 1д", callback_data=f"pay:ok:{target_uid}:1"),
                InlineKeyboardButton(text="✅ 7д", callback_data=f"pay:ok:{target_uid}:7"),
                InlineKeyboardButton(text="✅ 30д", callback_data=f"pay:ok:{target_uid}:30"),
                InlineKeyboardButton(text="✅ ♾", callback_data=f"pay:ok:{target_uid}:forever"),
            ],
            [
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"pay:no:{target_uid}"),
            ],
        ]
    )


def back_home_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ В меню", callback_data="nav:home")]]
    )


def back_admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="admin:home")]]
    )


def settings_kb(only_unique: bool) -> InlineKeyboardMarkup:
    mode_label = (
        "💎 Фильтр: Только NFT"
        if only_unique
        else "🎁 Фильтр: Все подарки"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=mode_label, callback_data="settings:toggle_unique")],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="nav:home")],
        ]
    )


def admin_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Выдать доступ", callback_data="admin:grant"),
                InlineKeyboardButton(text="⛔ Забрать доступ", callback_data="admin:revoke"),
            ],
            [
                InlineKeyboardButton(text="👛 Кошелёк", callback_data="admin:wallet"),
                InlineKeyboardButton(text="💰 Цена и расценки", callback_data="admin:price_rates"),
            ],
            [
                InlineKeyboardButton(text="🔗 Дрейн ссылка", callback_data="admin:drain_stub"),
                InlineKeyboardButton(text="💬 Скам оффер", callback_data="admin:offer"),
            ],
            [
                InlineKeyboardButton(text="👤 Контакт админа", callback_data="admin:contact"),
                InlineKeyboardButton(text="🧰 Модули", callback_data="admin:modules"),
            ],
            [
                InlineKeyboardButton(text="📢 Рассылка", callback_data="admin:broadcast"),
                InlineKeyboardButton(text="📋 Пользователи", callback_data="admin:list"),
            ],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="nav:home")],
        ]
    )


def grant_duration_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="1 день", callback_data="dur:1"),
                InlineKeyboardButton(text="7 дней", callback_data="dur:7"),
            ],
            [
                InlineKeyboardButton(text="30 дней", callback_data="dur:30"),
                InlineKeyboardButton(text="♾ Навсегда", callback_data="dur:forever"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="admin:home")],
        ]
    )


def scan_depth_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚡ 150", callback_data="depth:150"),
                InlineKeyboardButton(text="⚖️ 400", callback_data="depth:400"),
                InlineKeyboardButton(text="🔎 1000", callback_data="depth:1000"),
            ],
            [
                InlineKeyboardButton(text=f"🚀 Максимум ({MAX_SCAN_DEPTH})", callback_data=f"depth:{MAX_SCAN_DEPTH}"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="nav:home")],
        ]
    )


def gift_type_kb(default_only_unique: bool) -> InlineKeyboardMarkup:
    u_tag = " · авто" if default_only_unique else ""
    a_tag = " · авто" if not default_only_unique else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"💎 Только NFT{u_tag}", callback_data="gtype:unique")],
            [InlineKeyboardButton(text=f"🎁 Все подарки{a_tag}", callback_data="gtype:all")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="nav:home")],
        ]
    )


def gift_cap_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="1-2 шт.", callback_data="giftcap:1:2"),
                InlineKeyboardButton(text="До 3 шт.", callback_data="giftcap:1:3"),
            ],
            [
                InlineKeyboardButton(text="До 5 шт.", callback_data="giftcap:1:5"),
                InlineKeyboardButton(text="До 10 шт.", callback_data="giftcap:1:10"),
            ],
            [
                InlineKeyboardButton(text="🔹 Любое кол-во", callback_data="giftcap:1:0"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="nav:home")],
        ]
    )


# --- ОБЩИЕ РАЗДЕЛЫ ---
@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    user = message.from_user
    if not user:
        return
    await register_user(user.id, user.username)
    admin_link = await get_admin_contact_html()
    price_html = await get_price_html()
    modules_html = await get_modules_html()

    text = (
        f"⚡ <b>SCAM PACK</b>\n"
        f"<blockquote>"
        f"Набор инструментов для поиска целей с подарками и NFT,\n"
        f"работы с офферами и управления доступом."
        f"</blockquote>\n"
        f"<b>🧰 Что внутри:</b>\n"
        f"<blockquote>{modules_html}</blockquote>\n"
        f"<b>💳 Доступ:</b>\n"
        f"<blockquote>"
        f"💰 Цена: {price_html}\n"
        f"🛒 Админ: {admin_link}\n"
        f"🆔 Твой ID: <code>{user.id}</code>"
        f"</blockquote>\n"
        f"Выбирай раздел ниже:"
    )
    await message.answer(
        text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=main_menu_kb(user.id in ADMIN_IDS),
    )


@dp.callback_query(F.data == "nav:home")
async def cb_nav_home(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    uid = call.from_user.id
    admin_link = await get_admin_contact_html()
    price_html = await get_price_html()
    await show_screen(
        call,
        f"⚡ <b>SCAM PACK · МЕНЮ</b>\n"
        f"<blockquote>"
        f"💰 Цена: {price_html}\n"
        f"🛒 Админ: {admin_link}"
        f"</blockquote>",
        reply_markup=main_menu_kb(uid in ADMIN_IDS),
    )
    await call.answer()


# Страж доступа для раздела «Дрейн ссылка»
@dp.callback_query(F.data == "user:drain_link")
async def cb_user_drain_link(call: CallbackQuery) -> None:
    uid = call.from_user.id
    allowed, reason = await format_access_status(uid)
    if not allowed:
        admin_link = await get_admin_contact_html()
        price_html = await get_price_html()
        await show_screen(
            call,
            f"🔒 <b>ДОСТУП ЗАКРЫТ</b>\n"
            f"<blockquote>"
            f"Раздел закрыт, пока не куплен доступ.\n"
            f"Причина: {reason}\n"
            f"💰 Цена: {price_html}\n"
            f"🆔 Твой ID: <code>{uid}</code>\n"
            f"🛒 Покупка: {admin_link}"
            f"</blockquote>",
            reply_markup=main_menu_kb(uid in ADMIN_IDS),
        )
        await call.answer("Доступ закрыт", show_alert=True)
        return

    drain_html = await get_drain_link_html()
    await show_screen(
        call,
        f"🔗 <b>ДРЕЙН ССЫЛКА</b>\n"
        f"<blockquote>{drain_html}</blockquote>",
        reply_markup=back_home_kb(),
    )
    await call.answer()


# Страж доступа для раздела «Скам оффер»
@dp.callback_query(F.data == "user:offer")
async def cb_user_offer(call: CallbackQuery) -> None:
    uid = call.from_user.id
    allowed, reason = await format_access_status(uid)
    if not allowed:
        admin_link = await get_admin_contact_html()
        price_html = await get_price_html()
        await show_screen(
            call,
            f"🔒 <b>ДОСТУП ЗАКРЫТ</b>\n"
            f"<blockquote>"
            f"Раздел закрыт, пока не куплен доступ.\n"
            f"Причина: {reason}\n"
            f"💰 Цена: {price_html}\n"
            f"🆔 Твой ID: <code>{uid}</code>\n"
            f"🛒 Покупка: {admin_link}"
            f"</blockquote>",
            reply_markup=main_menu_kb(uid in ADMIN_IDS),
        )
        await call.answer("Доступ закрыт", show_alert=True)
        return

    offer_html = await get_offer_html()
    await show_screen(
        call,
        f"💬 <b>СКАМ ОФФЕР</b>\n"
        f"<blockquote>{offer_html}</blockquote>",
        reply_markup=back_home_kb(),
    )
    await call.answer()


# Раздел «Покупка»: реквизиты, кошелёк, расценка и кнопка «Я оплатил»
@dp.callback_query(F.data == "user:buy")
async def cb_user_buy(call: CallbackQuery) -> None:
    uid = call.from_user.id
    wallet_html = await get_wallet_html()
    price_html = await get_price_html()
    rates_html = await get_rates_html()
    admin_link = await get_admin_contact_html()

    text = (
        f"💳 <b>ПОКУПКА ДОСТУПА · SCAM PACK</b>\n"
        f"<blockquote>"
        f"👛 Кошелёк: {wallet_html}\n"
        f"💰 Базовая цена: {price_html}\n"
        f"📊 Расценки:\n{rates_html}\n"
        f"🆔 Твой ID: <code>{uid}</code>\n"
        f"🛒 Админ: {admin_link}"
        f"</blockquote>\n"
        f"<blockquote>После перевода нажми <b>«✅ Я оплатил»</b> — заявка уйдёт админу на проверку.</blockquote>"
    )
    await show_screen(call, text, reply_markup=buy_screen_kb())
    await call.answer()


# Обработчик кнопки «Я оплатил»: уведомляет администраторов с кнопками подтверждения/отклонения
@dp.callback_query(F.data == "buy:paid")
async def cb_buy_paid(call: CallbackQuery, bot: Bot) -> None:
    user = call.from_user
    uid = user.id
    uname = f"@{html.escape(user.username)}" if user.username else "—"
    full_name = html.escape(" ".join(p for p in (user.first_name, user.last_name) if p).strip() or "Без имени")
    wallet_html = await get_wallet_html()
    price_html = await get_price_html()

    admin_text = (
        f"🔔 <b>НОВАЯ ЗАЯВКА НА ОПЛАТУ</b>\n"
        f"<blockquote>"
        f"👤 Пользователь: {full_name} ({uname})\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"💰 Цена: {price_html}\n"
        f"👛 Кошелёк: {wallet_html}"
        f"</blockquote>\n"
        f"Выбери срок выдачи доступа или отклони заявку:"
    )

    notified = 0
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=admin_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=admin_payment_kb(uid),
            )
            notified += 1
        except Exception:
            pass

    if notified > 0:
        await call.answer("Заявка отправлена админу", show_alert=True)
        await show_screen(
            call,
            f"⏳ <b>ЗАЯВКА ОТПРАВЛЕНА</b>\n"
            f"<blockquote>"
            f"Администратор получил уведомление об оплате.\n"
            f"Твой ID: <code>{uid}</code>\n"
            f"Ожидай подтверждения доступа."
            f"</blockquote>",
            reply_markup=back_home_kb(),
        )
    else:
        await call.answer("Не удалось отправить уведомление админу", show_alert=True)


@dp.callback_query(F.data.startswith("pay:ok:"))
async def cb_admin_pay_ok(call: CallbackQuery, bot: Bot) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return

    parts = call.data.split(":")
    target_uid = int(parts[2])
    dur_raw = parts[3]

    if dur_raw == "forever":
        await grant_access(target_uid, days=None)
        label = "Навсегда"
    else:
        days = int(dur_raw)
        await grant_access(target_uid, days=days)
        label = f"{days} дн."

    try:
        await bot.send_message(
            chat_id=target_uid,
            text=(
                f"✅ <b>ОПЛАТА ПОДТВЕРЖДЕНА</b>\n"
                f"<blockquote>"
                f"Доступ к <b>SCAM PACK</b> выдан.\n"
                f"Срок: <code>{label}</code>"
                f"</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=main_menu_kb(target_uid in ADMIN_IDS),
        )
    except Exception:
        pass

    await show_screen(
        call,
        f"✅ <b>ОПЛАТА ПОДТВЕРЖДЕНА</b>\n"
        f"<blockquote>ID: <code>{target_uid}</code>\nДоступ выдан: <code>{label}</code></blockquote>",
        reply_markup=admin_menu_kb(),
    )
    await call.answer("Доступ выдан")


@dp.callback_query(F.data.startswith("pay:no:"))
async def cb_admin_pay_no(call: CallbackQuery, bot: Bot) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return

    target_uid = int(call.data.split(":")[2])
    admin_link = await get_admin_contact_html()

    try:
        await bot.send_message(
            chat_id=target_uid,
            text=(
                f"❌ <b>ОПЛАТА НЕ ПОДТВЕРЖДЕНА</b>\n"
                f"<blockquote>"
                f"Платёж не найден или отклонён.\n"
                f"Связь с админом: {admin_link}"
                f"</blockquote>"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=back_home_kb(),
        )
    except Exception:
        pass

    await show_screen(
        call,
        f"❌ <b>ЗАЯВКА ОТКЛОНЕНА</b>\n<blockquote>ID: <code>{target_uid}</code></blockquote>",
        reply_markup=admin_menu_kb(),
    )
    await call.answer("Заявка отклонена")


@dp.callback_query(F.data == "user:profile")
async def cb_user_profile(call: CallbackQuery) -> None:
    uid = call.from_user.id
    profile = await get_user_profile(uid)
    _, status_text = await format_access_status(uid)
    admin_link = await get_admin_contact_html()
    price_html = await get_price_html()
    uname = f"@{html.escape(profile['username'])}" if profile["username"] else "—"

    text = (
        f"👤 <b>ПРОФИЛЬ · SCAM PACK</b>\n"
        f"<blockquote>"
        f"Юзер: <code>{uname}</code>\n"
        f"ID: <code>{uid}</code>\n"
        f"Статус: {status_text}\n"
        f"Запусков: <code>{profile['scans_count']}</code>\n"
        f"Подарков найдено: <code>{profile['total_gifts_found']}</code>"
        f"</blockquote>\n"
        f"<blockquote>"
        f"💰 Цена: {price_html}\n"
        f"🛒 Админ: {admin_link}"
        f"</blockquote>"
    )
    await show_screen(call, text, reply_markup=main_menu_kb(uid in ADMIN_IDS))
    await call.answer()


@dp.callback_query(F.data == "user:settings")
async def cb_user_settings(call: CallbackQuery) -> None:
    uid = call.from_user.id
    profile = await get_user_profile(uid)
    only_unique = profile["default_only_unique"]
    mode_txt = "<code>Только NFT</code>" if only_unique else "<code>Все подарки</code>"

    text = (
        f"⚙️ <b>НАСТРОЙКИ</b>\n"
        f"<blockquote>"
        f"Режим по умолчанию: {mode_txt}\n"
        f"Формат выдачи: <code>Текст + ссылки на NFT</code>"
        f"</blockquote>"
    )
    await show_screen(call, text, reply_markup=settings_kb(only_unique))
    await call.answer()


@dp.callback_query(F.data == "settings:toggle_unique")
async def cb_toggle_unique(call: CallbackQuery) -> None:
    uid = call.from_user.id
    profile = await get_user_profile(uid)
    new_val = not profile["default_only_unique"]
    await set_default_only_unique(uid, new_val)
    mode_txt = "<code>Только NFT</code>" if new_val else "<code>Все подарки</code>"

    text = (
        f"⚙️ <b>НАСТРОЙКИ СОХРАНЕНЫ</b>\n"
        f"<blockquote>"
        f"Режим по умолчанию: {mode_txt}\n"
        f"Формат выдачи: <code>Текст + ссылки на NFT</code>"
        f"</blockquote>"
    )
    await show_screen(call, text, reply_markup=settings_kb(new_val))
    await call.answer("Сохранено")


@dp.callback_query(F.data == "user:info")
async def cb_user_info(call: CallbackQuery) -> None:
    uid = call.from_user.id
    modules_html = await get_modules_html()
    admin_link = await get_admin_contact_html()
    price_html = await get_price_html()
    text = (
        f"📖 <b>ИНФО · SCAM PACK</b>\n"
        f"<blockquote>{modules_html}</blockquote>\n"
        f"<blockquote>"
        f"💰 Цена: {price_html}\n"
        f"🔑 Твой ID: <code>{uid}</code>\n"
        f"🛒 Админ: {admin_link}"
        f"</blockquote>"
    )
    await show_screen(call, text, reply_markup=main_menu_kb(uid in ADMIN_IDS))
    await call.answer()


# --- ПОШАГОВЫЙ ЗАПУСК И ОСТАНОВКА ПАРСЕРА ---
@dp.callback_query(F.data == "parse:stop")
async def cb_parse_stop(call: CallbackQuery) -> None:
    uid = call.from_user.id
    ev = ACTIVE_CANCEL_EVENTS.get(uid)
    if ev and not ev.is_set():
        ev.set()
        await call.answer("Останавливаем парсинг...", show_alert=False)
    else:
        await call.answer("Активный запуск не найден", show_alert=False)


@dp.callback_query(F.data == "parse:start")
async def cb_parse_start(call: CallbackQuery, state: FSMContext) -> None:
    uid = call.from_user.id
    allowed, reason = await format_access_status(uid)
    if not allowed:
        admin_link = await get_admin_contact_html()
        price_html = await get_price_html()
        await show_screen(
            call,
            f"🔒 <b>ДОСТУП ЗАКРЫТ</b>\n"
            f"<blockquote>"
            f"Причина: {reason}\n"
            f"💰 Цена: {price_html}\n"
            f"Твой ID: <code>{uid}</code>\n"
            f"Купить доступ: {admin_link}"
            f"</blockquote>",
            reply_markup=main_menu_kb(uid in ADMIN_IDS),
        )
        await call.answer("Нет доступа", show_alert=True)
        return

    if uid in ACTIVE_CANCEL_EVENTS and not ACTIVE_CANCEL_EVENTS[uid].is_set():
        await call.answer("У вас уже запущен парсинг. Дождитесь завершения или нажмите «Остановить».", show_alert=True)
        return

    await state.set_state(ParseWizard.waiting_chat)
    await show_screen(
        call,
        "1️⃣ <b>Укажите цель</b>\n<blockquote>Отправь <code>@username</code>, ссылку или ID чата:</blockquote>",
        reply_markup=back_home_kb(),
    )
    await call.answer()


@dp.message(ParseWizard.waiting_chat)
async def step_chat(message: Message, state: FSMContext) -> None:
    raw_chat = (message.text or "").strip()
    wait_msg = await message.answer(
        "🔎 <b>Проверяем чат...</b>\n<blockquote>Убеждаемся, что чат существует и доступен.</blockquote>",
        parse_mode="HTML",
    )

    ok, normalized_chat, info_text = await validate_target_chat(raw_chat)
    if not ok:
        try:
            await wait_msg.edit_text(
                f"⚠️ <b>ЧАТ НЕ НАЙДЕН</b>\n"
                f"<blockquote>"
                f"{html.escape(info_text)}\n"
                f"Отправь корректный <code>@username</code>, ссылку или ID:"
                f"</blockquote>",
                parse_mode="HTML",
                reply_markup=back_home_kb(),
            )
        except Exception:
            await message.answer(
                f"⚠️ <b>ЧАТ НЕ НАЙДЕН</b>\n<blockquote>{html.escape(info_text)}</blockquote>",
                parse_mode="HTML",
                reply_markup=back_home_kb(),
            )
        return

    await state.update_data(
        target_chat=normalized_chat,
        chat_display=raw_chat,
        chat_title=info_text,
    )
    await state.set_state(ParseWizard.waiting_max_users)

    try:
        await wait_msg.edit_text(
            f"✅ Чат подтверждён: <b>{html.escape(info_text)}</b>\n\n"
            f"2️⃣ <b>Количество людей</b>\n"
            f"<blockquote>Сколько пользователей с подарками найти? (<code>1..{MAX_USER_LIMIT_PER_RUN}</code>)</blockquote>",
            parse_mode="HTML",
            reply_markup=back_home_kb(),
        )
    except Exception:
        await message.answer(
            f"2️⃣ <b>Количество людей</b>\n"
            f"<blockquote>Сколько пользователей с подарками найти? (<code>1..{MAX_USER_LIMIT_PER_RUN}</code>)</blockquote>",
            parse_mode="HTML",
            reply_markup=back_home_kb(),
        )


@dp.message(ParseWizard.waiting_max_users)
async def step_max_users(message: Message, state: FSMContext) -> None:
    raw_val = (message.text or "").strip().rstrip("\\").strip()
    if not raw_val.isdigit():
        await message.answer("<blockquote>Введи целое число.</blockquote>", parse_mode="HTML")
        return
    val = int(raw_val)
    if val < 1 or val > MAX_USER_LIMIT_PER_RUN:
        await message.answer(
            f"<blockquote>Укажи число от <code>1</code> до <code>{MAX_USER_LIMIT_PER_RUN}</code>.</blockquote>",
            parse_mode="HTML",
        )
        return

    await state.update_data(max_users=val)
    await state.set_state(ParseWizard.waiting_scan_depth)
    await message.answer(
        "3️⃣ <b>Глубина проверки</b>\n<blockquote>Сколько аккаунтов просканировать?</blockquote>",
        parse_mode="HTML",
        reply_markup=scan_depth_kb(),
    )


@dp.callback_query(ParseWizard.waiting_scan_depth, F.data.startswith("depth:"))
async def step_scan_depth(call: CallbackQuery, state: FSMContext) -> None:
    depth = int(call.data.split(":")[1])
    uid = call.from_user.id
    profile = await get_user_profile(uid)
    await state.update_data(max_candidates_scan=depth)
    await state.set_state(ParseWizard.waiting_gift_type)
    await show_screen(
        call,
        "4️⃣ <b>Тип подарков</b>\n<blockquote>Какие подарки учитывать при поиске?</blockquote>",
        reply_markup=gift_type_kb(profile["default_only_unique"]),
    )
    await call.answer()


@dp.callback_query(ParseWizard.waiting_gift_type, F.data.startswith("gtype:"))
async def step_gift_type(call: CallbackQuery, state: FSMContext) -> None:
    only_unique = call.data == "gtype:unique"
    await state.update_data(only_unique=only_unique)
    await state.set_state(ParseWizard.waiting_gift_cap)
    await show_screen(
        call,
        "5️⃣ <b>Лимит подарков у жертвы (ДО сколько штук)</b>\n"
        "<blockquote>Выбери диапазон/потолок кнопкой или введи число <code>N</code> (возьмём тех, у кого <code>1..N</code> подарков; <code>0</code> — любое кол-во):</blockquote>",
        reply_markup=gift_cap_kb(),
    )
    await call.answer()


async def _launch_parser(
    bot: Bot,
    state: FSMContext,
    uid: int,
    min_gifts: int,
    max_gifts: int | None,
    target_message: Message,
) -> None:
    allowed, reason = await format_access_status(uid)
    if not allowed:
        await state.clear()
        await target_message.answer(f"Доступ недоступен: {reason}")
        return

    if uid in ACTIVE_CANCEL_EVENTS and not ACTIVE_CANCEL_EVENTS[uid].is_set():
        await target_message.answer("Задача уже выполняется.")
        return

    data = await state.get_data()
    await state.clear()

    target_chat = data["target_chat"]
    chat_display = data.get("chat_display") or str(target_chat)
    max_users = data["max_users"]
    max_scan = data["max_candidates_scan"]
    only_unique = bool(data.get("only_unique", True))

    cancel_event = asyncio.Event()
    ACTIVE_CANCEL_EVENTS[uid] = cancel_event

    in_queue = SESSION_LOCK.locked()
    progress_msg = await target_message.answer(
        _render_progress_text(
            chat_display=chat_display,
            max_users=max_users,
            max_scan=max_scan,
            only_unique=only_unique,
            min_gifts=min_gifts,
            max_gifts=max_gifts,
            checked=0,
            found_cnt=0,
            stage="Поставлено в очередь" if in_queue else "Запускаем сессию",
            in_queue=in_queue,
        ),
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=stop_parse_kb(),
    )

    last_edit_ts = 0.0

    async def on_progress(checked: int, total: int, found_cnt: int, target_cnt: int, stage: str) -> None:
        nonlocal last_edit_ts
        now = time.monotonic()
        if "Нашли" not in stage and (now - last_edit_ts) < 1.8:
            return
        last_edit_ts = now
        try:
            await progress_msg.edit_text(
                _render_progress_text(
                    chat_display=chat_display,
                    max_users=target_cnt,
                    max_scan=total,
                    only_unique=only_unique,
                    min_gifts=min_gifts,
                    max_gifts=max_gifts,
                    checked=checked,
                    found_cnt=found_cnt,
                    stage=stage,
                    in_queue=False,
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=stop_parse_kb(),
            )
        except Exception:
            pass

    try:
        payload = await run_parser_task(
            target_chat=target_chat,
            max_users=max_users,
            max_candidates_scan=max_scan,
            only_unique_nft=only_unique,
            min_gifts=min_gifts,
            max_gifts=max_gifts,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        found_users = payload.get("users", [])
        gifts_total = sum(u.get("gifts_count", 0) for u in found_users)
        await record_scan_stats(uid, gifts_total)

        try:
            await progress_msg.delete()
        except Exception:
            pass

        messages = build_result_messages(chat_display, payload)
        for text_chunk in messages:
            await bot.send_message(
                chat_id=uid,
                text=text_chunk,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

        await bot.send_message(
            chat_id=uid,
            text="<blockquote>Готово. Выбери следующее действие в SCAM PACK:</blockquote>",
            parse_mode="HTML",
            reply_markup=main_menu_kb(uid in ADMIN_IDS),
        )
    except Exception as err:
        print(f"[ERROR] Parser task for {uid}: {err}")
        try:
            await progress_msg.delete()
        except Exception:
            pass
        await bot.send_message(
            chat_id=uid,
            text=(
                "⚠️ <b>НЕ УДАЛОСЬ ЗАВЕРШИТЬ ПОИСК</b>\n"
                "<blockquote>"
                "Чат недоступен или Telegram временно ограничил запросы.\n"
                "Попробуй другой чат или повтори чуть позже."
                "</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=main_menu_kb(uid in ADMIN_IDS),
        )
    finally:
        ACTIVE_CANCEL_EVENTS.pop(uid, None)


@dp.callback_query(ParseWizard.waiting_gift_cap, F.data.startswith("giftcap:"))
async def step_gift_cap_cb(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    parts = call.data.split(":")
    min_g = int(parts[1])
    max_g_raw = int(parts[2])
    max_g = None if max_g_raw <= 0 else max_g_raw
    await call.answer()
    if call.message is None:
        return
    await _launch_parser(
        bot=bot,
        state=state,
        uid=call.from_user.id,
        min_gifts=min_g,
        max_gifts=max_g,
        target_message=call.message,
    )


@dp.message(ParseWizard.waiting_gift_cap)
async def step_gift_cap_msg(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.from_user:
        return
    raw_val = (message.text or "").strip().rstrip("\\").strip()
    if not raw_val.isdigit():
        await message.answer(
            "<blockquote>Введи целое число: потолок «ДО» (например <code>3</code> или <code>5</code>), либо <code>0</code> — любое кол-во.</blockquote>",
            parse_mode="HTML",
        )
        return
    cap_val = int(raw_val)
    if cap_val < 0 or cap_val > 1000:
        await message.answer(
            "<blockquote>Укажи число от <code>0</code> до <code>1000</code>.</blockquote>",
            parse_mode="HTML",
        )
        return

    max_g = None if cap_val == 0 else cap_val
    await _launch_parser(
        bot=bot,
        state=state,
        uid=message.from_user.id,
        min_gifts=1,
        max_gifts=max_g,
        target_message=message,
    )


# --- АДМИН-ПАНЕЛЬ ---
@dp.callback_query(F.data == "admin:home")
async def cb_admin_home(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    wallet_html = await get_wallet_html()
    price_html = await get_price_html()
    await show_screen(
        call,
        f"🛠 <b>SCAM PACK · АДМИН-ПАНЕЛЬ</b>\n"
        f"<blockquote>"
        f"👛 Кошелёк: {wallet_html}\n"
        f"💰 Цена: {price_html}"
        f"</blockquote>",
        reply_markup=admin_menu_kb(),
    )
    await call.answer()


@dp.callback_query(F.data == "admin:grant")
async def cb_admin_grant(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    await state.set_state(AdminWizard.waiting_grant_user_id)
    await show_screen(
        call,
        "✅ <b>ВЫДАЧА ДОСТУПА</b>\n<blockquote>Введи числовой <code>user_id</code> пользователя:</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_grant_user_id)
async def step_admin_grant_id(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    raw_id = (message.text or "").strip()
    if not raw_id.isdigit():
        await message.answer("<blockquote>Нужен корректный числовой Telegram ID.</blockquote>", parse_mode="HTML")
        return

    target_id = int(raw_id)
    await state.update_data(target_user_id=target_id)
    await state.set_state(AdminWizard.waiting_grant_duration)
    await message.answer(
        f"⏳ <b>СРОК ДОСТУПА</b>\n<blockquote>Пользователь: <code>{target_id}</code></blockquote>",
        parse_mode="HTML",
        reply_markup=grant_duration_kb(),
    )


@dp.callback_query(AdminWizard.waiting_grant_duration, F.data.startswith("dur:"))
async def step_admin_grant_duration(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return

    dur_raw = call.data.split(":")[1]
    data = await state.get_data()
    target_id = data["target_user_id"]
    await state.clear()

    if dur_raw == "forever":
        await grant_access(target_id, days=None)
        label = "Навсегда"
    else:
        days = int(dur_raw)
        await grant_access(target_id, days=days)
        label = f"{days} дн."

    await show_screen(
        call,
        f"✅ <b>ДОСТУП ВЫДАН</b>\n"
        f"<blockquote>ID: <code>{target_id}</code>\nСрок: <code>{label}</code></blockquote>",
        reply_markup=admin_menu_kb(),
    )
    await call.answer()


@dp.callback_query(F.data == "admin:revoke")
async def cb_admin_revoke(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    await state.set_state(AdminWizard.waiting_revoke_user_id)
    await show_screen(
        call,
        "⛔ <b>ОТЗЫВ ДОСТУПА</b>\n<blockquote>Введи числовой <code>user_id</code> пользователя:</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_revoke_user_id)
async def step_admin_revoke_id(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    raw_id = (message.text or "").strip()
    if not raw_id.isdigit():
        await message.answer("<blockquote>Нужен корректный числовой Telegram ID.</blockquote>", parse_mode="HTML")
        return

    target_id = int(raw_id)
    await revoke_access(target_id)
    await state.clear()
    await message.answer(
        f"⛔ <b>ДОСТУП ОТКЛЮЧЁН</b>\n<blockquote>ID: <code>{target_id}</code></blockquote>",
        parse_mode="HTML",
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query(F.data == "admin:wallet")
async def cb_admin_wallet(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    current = await get_wallet_html()
    await state.set_state(AdminWizard.waiting_wallet)
    await show_screen(
        call,
        f"👛 <b>КОШЕЛЁК ДЛЯ ОПЛАТЫ</b>\n"
        f"<blockquote>Текущий: {current}\nОтправь новый адрес кошелька или реквизит:</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_wallet)
async def step_admin_wallet(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    val = (message.text or "").strip()
    if not val:
        await message.answer("<blockquote>Введи адрес кошелька.</blockquote>", parse_mode="HTML")
        return
    await set_setting("payment_wallet", val)
    await state.clear()
    new_html = await get_wallet_html()
    await message.answer(
        f"✅ <b>КОШЕЛЁК ОБНОВЛЁН</b>\n<blockquote>Новый: {new_html}</blockquote>",
        parse_mode="HTML",
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query(F.data == "admin:price_rates")
async def cb_admin_price_rates(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    current_price = await get_price_html()
    current_rates = await get_rates_html()
    await state.set_state(AdminWizard.waiting_access_price)
    await show_screen(
        call,
        f"💰 <b>ЦЕНА И РАСЦЕНКИ</b>\n"
        f"<blockquote>"
        f"Цена: {current_price}\n"
        f"Расценки:\n{current_rates}\n\n"
        f"Сначала отправь базовую цену (например <code>1 GRAM или 75 ⭐</code>):"
        f"</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_access_price)
async def step_admin_access_price(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    price_val = (message.text or "").strip()
    if not price_val:
        await message.answer("<blockquote>Введи базовую цену.</blockquote>", parse_mode="HTML")
        return
    await set_setting("access_price", price_val)
    await state.set_state(AdminWizard.waiting_rates)
    await message.answer(
        f"✅ Базовая цена сохранена: <code>{html.escape(price_val)}</code>\n\n"
        f"Теперь отправь текст расценок по тарифам/срокам:",
        parse_mode="HTML",
        reply_markup=back_admin_kb(),
    )


@dp.message(AdminWizard.waiting_rates)
async def step_admin_rates(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    rates_val = (message.text or "").strip()
    if not rates_val:
        await message.answer("<blockquote>Введи текст расценок.</blockquote>", parse_mode="HTML")
        return
    await set_setting("payment_rates", rates_val)
    await state.clear()
    await message.answer(
        f"✅ <b>РАСЦЕНКИ ОБНОВЛЕНЫ</b>\n<blockquote>{html.escape(rates_val)}</blockquote>",
        parse_mode="HTML",
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query(F.data == "admin:drain_stub")
async def cb_admin_drain_stub(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    current = await get_drain_link_html()
    await state.set_state(AdminWizard.waiting_drain_stub)
    await show_screen(
        call,
        f"🔗 <b>ДРЕЙН ССЫЛКА (ТЕКСТ РАЗДЕЛА)</b>\n"
        f"<blockquote>Текущий текст:\n{current}\n\nОтправь новый текст для раздела «Дрейн ссылка»:</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_drain_stub)
async def step_admin_drain_stub(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    val = (message.text or "").strip()
    if not val:
        await message.answer("<blockquote>Текст не может быть пустым.</blockquote>", parse_mode="HTML")
        return
    await set_setting(DRAIN_LINK_KEY, val)
    await state.clear()
    await message.answer(
        f"✅ <b>РАЗДЕЛ «ДРЕЙН ССЫЛКА» ОБНОВЛЁН</b>\n<blockquote>{html.escape(val)}</blockquote>",
        parse_mode="HTML",
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query(F.data == "admin:offer")
async def cb_admin_offer(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    current = await get_offer_html()
    await state.set_state(AdminWizard.waiting_offer)
    await show_screen(
        call,
        f"💬 <b>СКАМ ОФФЕР</b>\n"
        f"<blockquote>Текущий текст:\n{current}\n\nОтправь новый текст оффера:</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_offer)
async def step_admin_offer(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    val = (message.text or "").strip()
    if not val:
        await message.answer("<blockquote>Текст оффера не может быть пустым.</blockquote>", parse_mode="HTML")
        return
    await set_setting(OFFER_KEY, val)
    await state.clear()
    await message.answer(
        f"✅ <b>СКАМ ОФФЕР ОБНОВЛЁН</b>\n<blockquote>{html.escape(val)}</blockquote>",
        parse_mode="HTML",
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query(F.data == "admin:contact")
async def cb_admin_contact(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    current = await get_admin_contact_html()
    await state.set_state(AdminWizard.waiting_admin_contact)
    await show_screen(
        call,
        f"👤 <b>КОНТАКТ АДМИНА</b>\n"
        f"<blockquote>"
        f"Текущий: {current}\n"
        f"Отправь новый <code>@username</code> или ссылку (например <code>@my_shop</code>)."
        f"</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_admin_contact)
async def step_admin_contact(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    contact_val = (message.text or "").strip()
    if not contact_val:
        await message.answer("<blockquote>Введи непустой @username или ссылку.</blockquote>", parse_mode="HTML")
        return

    await set_setting("admin_contact", contact_val)
    await state.clear()
    new_html = await get_admin_contact_html()
    await message.answer(
        f"✅ <b>КОНТАКТ ОБНОВЛЁН</b>\n<blockquote>Новый контакт: {new_html}</blockquote>",
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query(F.data == "admin:modules")
async def cb_admin_modules(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    current = await get_modules_html()
    await state.set_state(AdminWizard.waiting_modules)
    await show_screen(
        call,
        f"🧰 <b>МОДУЛИ</b>\n"
        f"<blockquote>Текущий список:\n{current}\n\nОтправь новый список модулей (по строке на пункт):</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_modules)
async def step_admin_modules(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    val = (message.text or "").strip()
    if not val:
        await message.answer("<blockquote>Список не может быть пустым.</blockquote>", parse_mode="HTML")
        return
    await set_setting(MODULES_KEY, val)
    await state.clear()
    new_html = await get_modules_html()
    await message.answer(
        f"✅ <b>МОДУЛИ ОБНОВЛЕНЫ</b>\n<blockquote>{new_html}</blockquote>",
        parse_mode="HTML",
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query(F.data == "admin:broadcast")
async def cb_admin_broadcast(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return
    user_ids = await get_all_user_ids()
    await state.set_state(AdminWizard.waiting_broadcast_text)
    await show_screen(
        call,
        f"📢 <b>РАССЫЛКА ПОЛЬЗОВАТЕЛЯМ</b>\n"
        f"<blockquote>"
        f"Получателей в базе: <code>{len(user_ids)}</code>\n"
        f"Отправь текст сообщения, которое уйдёт всем:"
        f"</blockquote>",
        reply_markup=back_admin_kb(),
    )
    await call.answer()


@dp.message(AdminWizard.waiting_broadcast_text)
async def step_admin_broadcast(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    broadcast_text = (message.text or "").strip()
    if not broadcast_text:
        await message.answer("<blockquote>Текст рассылки не может быть пустым.</blockquote>", parse_mode="HTML")
        return

    await state.clear()
    user_ids = await get_all_user_ids()
    status_msg = await message.answer(
        f"📤 <b>Отправляем рассылку...</b>\n<blockquote>Всего получателей: <code>{len(user_ids)}</code></blockquote>",
        parse_mode="HTML",
    )

    sent = 0
    failed = 0

    for uid in user_ids:
        try:
            await bot.send_message(
                chat_id=uid,
                text=f"📣 <b>СООБЩЕНИЕ ОТ АДМИНА</b>\n<blockquote>{html.escape(broadcast_text)}</blockquote>",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    try:
        await status_msg.delete()
    except Exception:
        pass

    await message.answer(
        f"📢 <b>РАССЫЛКА ЗАВЕРШЕНА</b>\n"
        f"<blockquote>"
        f"✅ Доставлено: <code>{sent}</code>\n"
        f"⚠️ Не доставлено: <code>{failed}</code>"
        f"</blockquote>",
        parse_mode="HTML",
        reply_markup=admin_menu_kb(),
    )


@dp.callback_query(F.data == "admin:list")
async def cb_admin_list(call: CallbackQuery) -> None:
    if call.from_user.id not in ADMIN_IDS:
        await call.answer("Доступ запрещён.", show_alert=True)
        return

    rows = await get_recent_users(limit=25)
    if not rows:
        text = "🛠 <b>ПОЛЬЗОВАТЕЛИ</b>\n<blockquote>В базе пока пусто.</blockquote>"
    else:
        now = int(time.time())
        lines = []
        for uid, uname, acc_until, scans, gifts_total in rows:
            if acc_until == -1:
                status = "♾"
            elif acc_until > now:
                dt = datetime.datetime.fromtimestamp(acc_until).strftime("%d.%m")
                status = f"✅ до {dt}"
            else:
                status = "❌"
            uname_str = f"@{html.escape(uname)}" if uname else "—"
            lines.append(
                f"<code>{uid}</code> ({uname_str}) · {status} · запусков: <code>{scans}</code> · подарков: <code>{gifts_total}</code>"
            )
        text = "🛠 <b>ПОЛЬЗОВАТЕЛИ (ПОСЛЕДНИЕ 25)</b>\n<blockquote>" + "\n".join(lines) + "</blockquote>"

    await show_screen(call, text, reply_markup=admin_menu_kb())
    await call.answer()


async def main() -> None:
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Заполните BOT_TOKEN в config.py перед запуском.")
    await init_db()
    bot = Bot(token=BOT_TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
