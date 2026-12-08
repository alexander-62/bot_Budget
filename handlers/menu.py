import asyncio
import json
import logging
import os
import subprocess
import sys
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from config import BOT_TIMEZONE, PROFILE_ID, PROFILE_RUNTIME_DIR, TRACK_MONEY_SOURCE
from html import escape

from aiogram import Bot, Router, types
from aiogram.filters import CommandStart
from aiogram.types import FSInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder

from constants import MENU_LIMITS_CALLBACK, MENU_VIEW_EXPENSES_TEXT, MENU_VIEW_LIMITS_TEXT
from keyboards.limits import build_categories_keyboard, build_category_actions_keyboard
from keyboards.main import build_main_menu
from services.async_tools import run_blocking
from services.access import check_access_callback, check_access_message
from services.budget import get_category_details, get_month_totals, get_report_categories
from services.expenses import get_recent_expenses
from services.google_sheets import get_spreadsheet_url
from services.settings_middleware import abandon_sessions
from state.dialog_messages import close_dialog, dialog_result, dialog_step, is_current_action
from version import __version__

BASE_DIR = Path(__file__).resolve().parents[1]
RESTART_NOTICE_FILE = PROFILE_RUNTIME_DIR / ".restart_notice.json"
BOT_LOG_FILE = PROFILE_RUNTIME_DIR / "bot.log"
LOG_EXPORT_DIR = PROFILE_RUNTIME_DIR / ".log_exports"

router = Router()
_restart_in_progress = False


@dataclass(frozen=True)
class GitPullResult:
    ok: bool
    before_sha: str = ""
    after_sha: str = ""
    user_message: str = ""
    log_message: str = ""


from services.money import (
    format_number as _format_eur_rounded,
    format_money_or_dash as _format_money_or_dash,
    format_remaining_with_alert as _format_remaining_with_alert,
    currency_symbol,
    format_money_exact,
)

def _write_restart_notice(chat_id: int, username: str | None, *, updated: bool) -> None:
    RESTART_NOTICE_FILE.parent.mkdir(parents=True, exist_ok=True)
    RESTART_NOTICE_FILE.write_text(
        json.dumps(
            {
                "chat_id": chat_id,
                "username": username,
                "updated": updated,
                "previous_version": __version__,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _create_log_export_snapshot() -> Path:
    LOG_EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    export_path = LOG_EXPORT_DIR / f"bot-log-{timestamp}.txt"
    with BOT_LOG_FILE.open("rb") as source, export_path.open("wb") as target:
        target.write(source.read())
    return export_path


async def _send_limits(target_message: types.Message) -> None:
    try:
        categories = await run_blocking(get_report_categories)
        month_limit, month_spent, month_remaining = await run_blocking(get_month_totals)
    except Exception:
        logging.exception("Ошибка чтения лимитов из Google Sheets")
        await dialog_step(target_message, "Не удалось загрузить лимиты. Попробуйте позже.")
        return

    try:
        limit_fmt = _format_money_or_dash(month_limit)
        spent_fmt = _format_eur_rounded(month_spent)
        remaining_fmt = _format_remaining_with_alert(month_remaining)
    except Exception:
        logging.exception("Ошибка форматирования значений лимитов")
        await dialog_step(target_message, "Не удалось загрузить лимиты. Попробуйте позже.")
        return

    today = datetime.now(ZoneInfo(BOT_TIMEZONE)).date()
    days_left = monthrange(today.year, today.month)[1] - today.day

    text = (
        "📌 Лимит:\n"
        f"<b>{limit_fmt}</b>\n\n"
        "💸 Потрачено:\n"
        f"<b>{spent_fmt} {currency_symbol()}</b>\n\n"
        "💰 Осталось:\n"
        f"<b>{remaining_fmt}</b>\n\n"
        "📅 Дней до конца месяца:\n"
        f"<b>{days_left}</b>"
    )
    from services.budget_settings import cached_settings
    if not cached_settings().monthly_limits_enabled:
        text = f"📊 Расходы за месяц\n\n💸 Потрачено: <b>{spent_fmt} {currency_symbol()}</b>"
    await dialog_step(target_message, text, reply_markup=build_categories_keyboard(categories))


async def _send_recent_expenses(target_message: types.Message, limit: int = 5) -> None:
    try:
        if TRACK_MONEY_SOURCE:
            recent = await run_blocking(get_recent_expenses, limit, include_source=True)
        else:
            recent = await run_blocking(get_recent_expenses, limit)
    except Exception:
        logging.exception("Ошибка чтения последних трат из Google Sheets")
        await dialog_step(target_message, "Не удалось загрузить траты. Попробуйте позже.")
        return

    if not recent:
        await dialog_step(target_message, "Траты не найдены.")
        return

    lines = [f"Последние {len(recent)} трат:"]
    for idx, item in enumerate(recent, start=1):
        date_value, username_value, category_value, subcategory_value, amount_value, comment_value = item[:6]
        lines.append(f"{idx}. <b>{date_value}</b> | <b>{format_money_exact(amount_value)}</b> | <b>{escape(subcategory_value)}</b>")
        details = [f"Пользователь: {escape(username_value)}"]
        if category_value:
            details.append(f"Категория: {escape(category_value)}")
        lines.append(" | ".join(details))
        if comment_value:
            lines.append(f"Комментарий: {escape(comment_value)}")
        if TRACK_MONEY_SOURCE:
            source = item[6] if len(item) > 6 else ""
            lines.append(f"Источник: {escape(source or 'Не указан')}")
        lines.append("")

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Открыть гугл таблицу", url=get_spreadsheet_url())
    markup = keyboard.as_markup()
    await dialog_result(
        target_message, "\n".join(lines).strip(),
        reply_markup=markup, retained_markup=markup,
    )


async def _restart_process_after_delay(delay_seconds: int = 5) -> None:
    helper_code = (
        "import subprocess, sys, time\n"
        f"time.sleep({delay_seconds})\n"
        f"subprocess.run([sys.executable, 'manage_bot.py', 'start', '--profile', {PROFILE_ID!r}], cwd={str(BASE_DIR)!r}, check=False)\n"
    )
    kwargs = {
        "cwd": str(BASE_DIR),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        creationflags = 0
        creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if creationflags:
            kwargs["creationflags"] = creationflags

    try:
        subprocess.Popen([sys.executable, "-c", helper_code], **kwargs)
    except Exception:
        logging.exception("Не удалось запустить helper для перезапуска")
        return

    os._exit(0)


def _run_git_pull() -> tuple[bool, str, str]:
    git_check = subprocess.run(
        ["git", "--version"],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if git_check.returncode != 0:
        return GitPullResult(
            ok=False,
            user_message="Не удалось обновиться: Git не найден на машине.",
            log_message=(git_check.stderr or git_check.stdout).strip(),
        )

    fetch = subprocess.run(
        ["git", "fetch", "origin", "main"],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if fetch.returncode != 0:
        return GitPullResult(
            ok=False,
            user_message="Не удалось обновиться: не удалось получить обновления из GitHub.",
            log_message=(fetch.stderr or fetch.stdout).strip(),
        )

    branch = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if branch.returncode != 0:
        return GitPullResult(
            ok=False,
            user_message="Не удалось обновиться: не удалось определить текущую ветку Git.",
            log_message=(branch.stderr or branch.stdout).strip(),
        )

    current_branch = branch.stdout.strip()
    if current_branch.lower() != "main":
        switch = subprocess.run(
            ["git", "switch", "main"],
            cwd=BASE_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if switch.returncode != 0:
            create_main = subprocess.run(
                ["git", "switch", "-c", "main", "--track", "origin/main"],
                cwd=BASE_DIR,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if create_main.returncode != 0:
                return GitPullResult(
                    ok=False,
                    user_message="Не удалось обновиться: не получилось создать локальную ветку main.",
                    log_message=(create_main.stderr or create_main.stdout).strip(),
                )
        current_branch = "main"

    before = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if before.returncode != 0:
        return GitPullResult(
            ok=False,
            user_message="Не удалось обновиться: не удалось прочитать текущий commit.",
            log_message=before.stderr.strip() or before.stdout.strip(),
        )

    pull = subprocess.run(
        ["git", "pull", "--ff-only", "origin", "main"],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if pull.returncode != 0:
        message = (pull.stderr or pull.stdout).strip()
        lowered = message.lower()
        if "not possible to fast-forward" in lowered or "fast-forward" in lowered:
            user_message = "Не удалось обновиться: локальная ветка main не fast-forward к origin/main."
        elif "local changes" in lowered or "would be overwritten" in lowered:
            user_message = "Не удалось обновиться: есть локальные изменения в репозитории."
        elif "could not resolve host" in lowered or "failed to connect" in lowered:
            user_message = "Не удалось обновиться: нет соединения с GitHub."
        else:
            user_message = "Не удалось обновиться: git pull завершился ошибкой."
        return GitPullResult(
            ok=False,
            user_message=user_message,
            log_message=message,
        )

    after = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if after.returncode != 0:
        return GitPullResult(
            ok=False,
            user_message="Обновление скачано, но не удалось прочитать новый commit.",
            log_message=after.stderr.strip() or after.stdout.strip(),
        )

    return GitPullResult(
        ok=True,
        before_sha=before.stdout.strip(),
        after_sha=after.stdout.strip(),
    )


async def send_main_menu(
    message: types.Message | types.InaccessibleMessage,
    text: str,
    *,
    reopen: bool = False,
) -> None:
    await dialog_step(
        message, text,
        reply_markup=build_main_menu(is_persistent=True if reopen else None),
        preserve_inline_step=reopen,
    )


async def reopen_menu_after_callback(
    callback: types.CallbackQuery,
    alert: str = "Шаг устарел, начните заново",
) -> None:
    await callback.answer(alert, show_alert=True)
    if callback.message is not None:
        await send_main_menu(callback.message, "Выберите действие из меню.", reopen=True)


@router.message(CommandStart())
async def cmd_start(message: types.Message) -> None:
    if not await check_access_message(message):
        return
    await send_main_menu(message, "Привет! Выберите действие из меню.")


@router.message(
    lambda message: bool(message.text) and message.text.endswith((MENU_VIEW_LIMITS_TEXT, "Расходы за месяц"))
)
async def view_limits_handler(message: types.Message) -> None:
    if not await check_access_message(message):
        return
    await _send_limits(message)


@router.message(
    lambda message: bool(message.text) and message.text.endswith(MENU_VIEW_EXPENSES_TEXT)
)
async def view_recent_expenses_handler(message: types.Message) -> None:
    if not await check_access_message(message):
        return
    await _send_recent_expenses(message, limit=5)


@router.message(lambda message: bool(message.text) and message.text.strip().lower() == "лог")
async def send_log_handler(message: types.Message, bot: Bot) -> None:
    if not await check_access_message(message):
        return

    if not BOT_LOG_FILE.exists() or not BOT_LOG_FILE.is_file():
        await dialog_step(message, "Файл bot.log не найден.")
        return

    export_path: Path | None = None
    try:
        export_path = await asyncio.to_thread(_create_log_export_snapshot)
        await bot.send_document(
            chat_id=message.chat.id,
            document=FSInputFile(export_path, filename="bot.log.txt"),
            caption="Актуальный bot.log",
        )
    except Exception:
        logging.exception("Не удалось отправить bot.log")
        await dialog_step(message, "Не удалось отправить bot.log. Попробуйте позже.")
    finally:
        if export_path is not None:
            try:
                export_path.unlink(missing_ok=True)
            except Exception:
                logging.exception("Не удалось удалить временную копию bot.log")


@router.message(lambda message: bool(message.text) and message.text.strip().lower() == "перезапуск")
async def restart_handler(message: types.Message) -> None:
    global _restart_in_progress

    if not await check_access_message(message):
        return

    if _restart_in_progress:
        await dialog_step(message, "Перезапуск уже запущен. Подождите несколько секунд.")
        return

    _restart_in_progress = True
    logging.warning("Запрошен удаленный перезапуск бота пользователем @%s", message.from_user.username if message.from_user else "unknown")
    await dialog_step(message, "Проверяю обновления...")

    try:
        pull_result = await asyncio.to_thread(_run_git_pull)
    except Exception:
        logging.exception("Ошибка обновления из GitHub")
        _restart_in_progress = False
        await dialog_step(message, "Не удалось обновиться. Попробуйте позже.")
        return

    if not pull_result.ok:
        _restart_in_progress = False
        logging.warning("Удаленный перезапуск: обновление не выполнено: %s", pull_result.log_message)
        await dialog_step(message, pull_result.user_message or "Не удалось обновиться. Попробуйте позже.")
        return

    try:
        _write_restart_notice(
            chat_id=message.chat.id,
            username=message.from_user.username if message.from_user else None,
            updated=pull_result.before_sha != pull_result.after_sha,
        )
    except OSError:
        logging.exception("Не удалось записать marker перезапуска")
        _restart_in_progress = False
        await dialog_step(message, "Не удалось подготовить перезапуск. Попробуйте позже.")
        return

    await close_dialog()
    asyncio.create_task(_restart_process_after_delay(5))


@router.callback_query(lambda c: c.data == MENU_LIMITS_CALLBACK)
async def view_limits_from_main_menu(callback: types.CallbackQuery) -> None:
    if not await check_access_callback(callback):
        return
    await callback.answer()
    if isinstance(callback.message, types.Message):
        abandon_sessions(callback.from_user.id)
        await _send_limits(callback.message)


@router.callback_query(lambda c: c.data and c.data.startswith("viewcat:"))
async def category_click_handler(callback: types.CallbackQuery) -> None:
    if not await check_access_callback(callback):
        return

    category_idx_raw = callback.data.split(":", 1)[1]
    if (not isinstance(callback.message, types.Message)
            or not is_current_action(callback.message, callback.data, shared=category_idx_raw != "close")):
        await callback.answer("Отчёт устарел. Откройте его заново.", show_alert=True)
        return

    if category_idx_raw == "close":
        await close_dialog()
        await callback.answer()
        return

    if not category_idx_raw.isdigit():
        await callback.answer("Некорректная категория.", show_alert=True)
        return

    category_idx = int(category_idx_raw)

    try:
        categories = await run_blocking(get_report_categories)
        if category_idx < 0 or category_idx >= len(categories):
            await callback.answer("Категория больше не актуальна. Обновите меню.", show_alert=True)
            return

        category_name = categories[category_idx]
        (
            category_title,
            category_limit,
            category_spent,
            category_remaining,
            subcategories,
        ) = await run_blocking(get_category_details, category_name)
    except Exception:
        logging.exception("Ошибка чтения категории из Google Sheets")
        await callback.answer("Не удалось загрузить категорию.", show_alert=True)
        return

    from services.budget_views import format_category_card
    text = format_category_card((category_title, category_limit, category_spent, category_remaining, subcategories))

    abandon_sessions(callback.from_user.id)
    await callback.answer()
    await dialog_step(callback.message, text, reply_markup=build_category_actions_keyboard())


@router.message(lambda m: bool(m.text and m.text.strip().lower() in {"/cancel", "отмена"}))
async def close_menu_dialog(message: types.Message) -> None:
    if await check_access_message(message):
        await close_dialog()


@router.message()
async def fallback_handler(message: types.Message) -> None:
    if not await check_access_message(message):
        return
    await send_main_menu(message, "Выберите действие из меню.")
