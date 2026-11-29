import asyncio
import re
from typing import Awaitable, Callable
from pyrogram import Client, raw
from pyrogram.errors import (
    ChannelInvalid,
    ChannelPrivate,
    ChatAdminRequired,
    FloodWait,
    PeerIdInvalid,
    UsernameInvalid,
    UsernameNotOccupied,
)
from config import (
    API_HASH,
    API_ID,
    BASE_DIR,
    HISTORY_LIMIT,
    REQUEST_DELAY_SEC,
    SESSION_NAME,
)

SESSION_LOCK = asyncio.Lock()

ProgressCallback = Callable[[int, int, int, int, str], Awaitable[None]]


def normalize_chat_input(raw_chat: str) -> str | int:
    value = raw_chat.strip()
    if value.startswith("https://t.me/"):
        value = value[len("https://t.me/") :]
    elif value.startswith("http://t.me/"):
        value = value[len("http://t.me/") :]
    elif value.startswith("t.me/"):
        value = value[len("t.me/") :]

    value = value.split("?")[0].strip("/")

    if re.fullmatch(r"-?\d+", value):
        return int(value)

    if value.startswith("@"):
        return value

    return f"@{value}"


async def validate_target_chat(raw_chat: str) -> tuple[bool, str | int, str]:
    cleaned = (raw_chat or "").strip()
    if not cleaned:
        return False, "", "Укажите @username, ссылку t.me/... или числовой ID чата."

    target = normalize_chat_input(cleaned)

    if isinstance(target, str):
        uname = target.lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", uname):
            return (
                False,
                target,
                "Некорректный формат чата. Укажите существующий @username, ссылку t.me/... или ID.",
            )

    async with SESSION_LOCK:
        app = Client(
            name=SESSION_NAME,
            api_id=API_ID,
            api_hash=API_HASH,
            workdir=str(BASE_DIR),
        )
        try:
            async with app:
                chat = await app.get_chat(target)
                title = getattr(chat, "title", None) or getattr(chat, "username", None) or str(target)
                return True, target, str(title)
        except (UsernameInvalid, UsernameNotOccupied):
            return False, target, "Чат с таким @username не найден в Telegram."
        except (ChannelInvalid, PeerIdInvalid):
            return False, target, "Не удалось найти чат по указанному ID или ссылке."
        except ChannelPrivate:
            return (
                False,
                target,
                "Этот чат приватный или аккаунт парсера не состоит в нём.",
            )
        except FloodWait as err:
            return (
                False,
                target,
                f"Telegram временно ограничил запросы. Повторите через {err.value + 1} сек.",
            )
        except Exception as err:
            print(f"[VALIDATE_ERR {target}]: {err!r}")
            return (
                False,
                target,
                "Не удалось открыть указанный чат. Проверьте ссылку, @username или доступ.",
            )


async def _extract_user_gifts_info(app: Client, user, only_unique_nft: bool) -> dict:
    peer = await app.resolve_peer(user.id)
    gifts: list[dict] = []

    response = await app.invoke(
        raw.functions.payments.GetSavedStarGifts(
            peer=peer,
            offset="",
            limit=100,
        )
    )

    raw_gifts = getattr(response, "gifts", []) or []
    for saved in raw_gifts:
        gift_obj = getattr(saved, "gift", None)
        if gift_obj is None:
            continue

        is_unique = isinstance(gift_obj, raw.types.StarGiftUnique)
        if only_unique_nft and not is_unique:
            continue

        slug = getattr(gift_obj, "slug", None)
        nft_url = f"https://t.me/nft/{slug}" if slug else None

        gifts.append(
            {
                "id": getattr(gift_obj, "id", None),
                "title": getattr(gift_obj, "title", None),
                "slug": slug,
                "url": nft_url,
                "num": getattr(gift_obj, "num", None),
                "is_unique_nft": is_unique,
            }
        )

    return {
        "user_id": user.id,
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "gifts_count": len(gifts),
        "gifts": gifts,
    }


def _matches_gift_count_filter(
    gifts_count: int,
    min_gifts: int = 1,
    max_gifts: int | None = None,
) -> bool:
    if gifts_count <= 0:
        return False
    if min_gifts > 1 and gifts_count < min_gifts:
        return False
    if max_gifts is not None and gifts_count > max_gifts:
        return False
    return True


def _should_skip_user(user) -> bool:
    if user is None or getattr(user, "id", None) is None:
        return True
    if getattr(user, "is_bot", False):
        return True
    return False


async def run_parser_task(
    target_chat: str | int,
    max_users: int,
    max_candidates_scan: int,
    only_unique_nft: bool,
    min_gifts: int = 1,
    max_gifts: int | None = None,
    cancel_event: asyncio.Event | None = None,
    on_progress: ProgressCallback | None = None,
) -> dict:
    min_gifts = max(1, int(min_gifts or 1))
    max_gifts = int(max_gifts) if max_gifts is not None else None

    async with SESSION_LOCK:
        collected: list[dict] = []
        seen_ids: set[int] = set()
        checked_count = 0
        members_read = 0
        messages_read = 0
        gift_errors = 0
        stopped_by_user = False

        if cancel_event is not None and cancel_event.is_set():
            stopped_by_user = True

        app = Client(
            name=SESSION_NAME,
            api_id=API_ID,
            api_hash=API_HASH,
            workdir=str(BASE_DIR),
        )

        async with app:
            if on_progress is not None and not stopped_by_user:
                await on_progress(0, max_candidates_scan, 0, max_users, "Сканируем участников")

            async def process_user(user) -> None:
                nonlocal checked_count, gift_errors, stopped_by_user

                if cancel_event is not None and cancel_event.is_set():
                    stopped_by_user = True
                    return

                if len(collected) >= max_users or checked_count >= max_candidates_scan:
                    return
                if _should_skip_user(user) or user.id in seen_ids:
                    return

                seen_ids.add(user.id)
                checked_count += 1

                try:
                    info = await _extract_user_gifts_info(
                        app,
                        user,
                        only_unique_nft=only_unique_nft,
                    )
                except FloodWait as err:
                    wait_sec = err.value + 1
                    print(f"[FLOOD] Ждём {wait_sec} сек...")
                    if on_progress is not None:
                        await on_progress(
                            checked_count,
                            max_candidates_scan,
                            len(collected),
                            max_users,
                            f"Пауза лимита ({wait_sec}с)",
                        )
                    await asyncio.sleep(wait_sec)
                    if cancel_event is not None and cancel_event.is_set():
                        stopped_by_user = True
                        return
                    try:
                        info = await _extract_user_gifts_info(
                            app,
                            user,
                            only_unique_nft=only_unique_nft,
                        )
                    except Exception as err2:
                        gift_errors += 1
                        if gift_errors <= 10:
                            print(f"[GIFT_ERR retry user={user.id} @{user.username}]: {err2!r}")
                        return
                except Exception as err:
                    gift_errors += 1
                    if gift_errors <= 10:
                        print(f"[GIFT_ERR user={user.id} @{user.username}]: {err!r}")
                    return

                if _matches_gift_count_filter(
                    info["gifts_count"],
                    min_gifts=min_gifts,
                    max_gifts=max_gifts,
                ):
                    collected.append(info)
                    print(
                        f"[FOUND {len(collected)}/{max_users}] "
                        f"user_id={info['user_id']} (@{info['username']}) "
                        f"подарков={info['gifts_count']} (диапазон={min_gifts}..{max_gifts or '∞'}, проверено {checked_count})"
                    )
                    if on_progress is not None:
                        await on_progress(
                            checked_count,
                            max_candidates_scan,
                            len(collected),
                            max_users,
                            "Нашли владельца подарка",
                        )
                elif on_progress is not None and (checked_count % 5 == 0):
                    await on_progress(
                        checked_count,
                        max_candidates_scan,
                        len(collected),
                        max_users,
                        "Проверяем профили",
                    )

                if REQUEST_DELAY_SEC > 0 and not (cancel_event and cancel_event.is_set()):
                    await asyncio.sleep(REQUEST_DELAY_SEC)

            if not stopped_by_user:
                try:
                    async for member in app.get_chat_members(target_chat):
                        members_read += 1
                        if cancel_event is not None and cancel_event.is_set():
                            stopped_by_user = True
                            break
                        if len(collected) >= max_users or checked_count >= max_candidates_scan:
                            break
                        await process_user(getattr(member, "user", None))
                except (ChatAdminRequired, Exception) as err:
                    print(f"[WARN] get_chat_members прерван ({err!r}), добираем по истории...")

            # Всегда добираем из истории, если участников не хватило или список участников оборвался
            if (
                not stopped_by_user
                and len(collected) < max_users
                and checked_count < max_candidates_scan
            ):
                if on_progress is not None:
                    await on_progress(
                        checked_count,
                        max_candidates_scan,
                        len(collected),
                        max_users,
                        "Читаем историю чата",
                    )
                hist_limit = max(HISTORY_LIMIT, max_candidates_scan * 6, 1000)
                async for message in app.get_chat_history(
                    target_chat,
                    limit=hist_limit,
                ):
                    messages_read += 1
                    if cancel_event is not None and cancel_event.is_set():
                        stopped_by_user = True
                        break
                    if len(collected) >= max_users or checked_count >= max_candidates_scan:
                        break
                    await process_user(getattr(message, "from_user", None))

        print(
            f"[DONE] Участников: {members_read}, сообщений: {messages_read}, "
            f"проверено: {checked_count}, ошибок_подарков: {gift_errors}, "
            f"найдено: {len(collected)}, диапазон: {min_gifts}..{max_gifts or '∞'}, остановлено: {stopped_by_user}"
        )
        return {
            "users": collected,
            "checked_count": checked_count,
            "messages_read": messages_read,
            "stopped": stopped_by_user,
        }
