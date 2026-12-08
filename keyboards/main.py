from aiogram.types import KeyboardButton, ReplyKeyboardMarkup, WebAppInfo

import config
from config import WEBAPP_URL
from services.budget_settings import cached_settings
from constants import (
    MENU_EXPENSES_TEXT,
    MENU_SHOPPING_TEXT,
    MENU_VIEW_EXPENSES_TEXT,
    MENU_VIEW_LIMITS_TEXT,
    MENU_WEBAPP_TEXT,
)


def build_main_menu(*, is_persistent: bool | None = None) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text=f"📊 {MENU_VIEW_LIMITS_TEXT}" if cached_settings().monthly_limits_enabled else "📊 Расходы за месяц"),
                KeyboardButton(text=f"🧾 {MENU_VIEW_EXPENSES_TEXT}"),
            ],
            [
                KeyboardButton(text=f"💸 {MENU_EXPENSES_TEXT}"),
                KeyboardButton(text=f"🛒 {MENU_SHOPPING_TEXT}"),
            ],
            [KeyboardButton(text="⚙️ Настройки")],
            *([[KeyboardButton(text="📅 Будущие траты")]] if config.PLANNED_EXPENSES_ENABLED else []),
            [
                KeyboardButton(
                    text=f"🌐 {MENU_WEBAPP_TEXT}",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                ),
            ],
        ],
        is_persistent=is_persistent,
        resize_keyboard=True,
        one_time_keyboard=False,
    )
