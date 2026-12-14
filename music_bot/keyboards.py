from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="🎵 Найти песню"),
            KeyboardButton(text="ℹ️ Помощь"),
        ]
    ],
    resize_keyboard=True,
    is_persistent=True,
    input_field_placeholder="Название песни или ссылка",
)


def admin_keyboard(maintenance: bool) -> InlineKeyboardMarkup:
    maintenance_text = (
        "Выключить техработы" if maintenance else "Включить техработы"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Статистика", callback_data="admin:stats")],
            [
                InlineKeyboardButton(
                    text="Статистика источников",
                    callback_data="admin:sources",
                ),
                InlineKeyboardButton(
                    text="Диагностика",
                    callback_data="admin:diagnostics",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Найти пользователя",
                    callback_data="admin:user:lookup",
                ),
                InlineKeyboardButton(
                    text="Очередь загрузок",
                    callback_data="admin:queue",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Экспорт пользователей CSV",
                    callback_data="admin:export_users",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Создать рассылку",
                    callback_data="admin:broadcast",
                )
            ],
            [
                InlineKeyboardButton(
                    text="История рассылок",
                    callback_data="admin:broadcasts",
                ),
                InlineKeyboardButton(
                    text="Лимиты и антиспам",
                    callback_data="admin:settings",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Flyer: подписки",
                    callback_data="admin:flyer",
                )
            ],
            [
                InlineKeyboardButton(
                    text=maintenance_text,
                    callback_data="admin:maintenance",
                )
            ],
        ]
    )


def admin_user_keyboard(
    user_id: int,
    priority: bool,
    banned: bool,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=(
                        "Снять приоритет"
                        if priority
                        else "Выдать постоянный приоритет"
                    ),
                    callback_data=(
                        f"admin:user:priority:{user_id}:{int(not priority)}"
                    ),
                )
            ],
            [
                InlineKeyboardButton(
                    text="Разблокировать" if banned else "Заблокировать",
                    callback_data=f"admin:user:ban:{user_id}:{int(not banned)}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Назад в админ-панель",
                    callback_data="admin:menu",
                )
            ],
        ]
    )


def admin_queue_keyboard(
    pending_jobs: list,
    page: int = 0,
    total_pending: int | None = None,
) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(
                text=f"Отменить #{job.request_id}",
                callback_data=f"admin:queue:cancel:{job.request_id}",
            )
        ]
        for job in pending_jobs[:10]
    ]
    buttons.extend(
        [
            [
                InlineKeyboardButton(
                    text="Обновить",
                    callback_data="admin:queue:refresh",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Назад в админ-панель",
                    callback_data="admin:menu",
                )
            ],
        ]
    )
    if total_pending is not None and total_pending > 10:
        navigation = []
        if page > 0:
            navigation.append(
                InlineKeyboardButton(
                    text="←",
                    callback_data=f"admin:queue:page:{page - 1}",
                )
            )
        if (page + 1) * 10 < total_pending:
            navigation.append(
                InlineKeyboardButton(
                    text="→",
                    callback_data=f"admin:queue:page:{page + 1}",
                )
            )
        if navigation:
            buttons.insert(-1, navigation)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Длительность трека",
                    callback_data="admin:setting:max_duration_minutes",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Размер очереди",
                    callback_data="admin:setting:max_pending_downloads",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Пауза между запросами",
                    callback_data="admin:setting:spam_cooldown_seconds",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Лимит запросов в час",
                    callback_data="admin:setting:max_requests_per_hour",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Назад в админ-панель",
                    callback_data="admin:menu",
                )
            ],
        ]
    )


def flyer_admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Проверить API-ключ",
                    callback_data="admin:flyer:refresh",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Статистика проверок",
                    callback_data="admin:flyer:stats",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Назад в админ-панель",
                    callback_data="admin:menu",
                )
            ],
        ]
    )


def admin_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Назад", callback_data="admin:menu")]
        ]
    )


def broadcast_confirmation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Отправить рассылку",
                    callback_data="admin:broadcast:confirm",
                ),
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data="admin:broadcast:cancel",
                ),
            ]
        ]
    )


def broadcast_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data="admin:broadcast:cancel",
                )
            ]
        ]
    )


def search_again_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Попробовать ещё",
                    callback_data="user:search",
                )
            ]
        ]
    )


def audio_actions_keyboard(source_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Источник", url=source_url),
                InlineKeyboardButton(
                    text="Найти ещё",
                    callback_data="user:search",
                ),
            ]
        ]
    )
