import pyrogram
from pyrogram.client import Client

from kmua import common, database
from kmua.i18n import i18n

locales = i18n.get_available_locales()

LOCALE_NAMES = {
    "vi-VN": "🇻🇳 Tiếng Việt",
    "en": "🇬🇧 English",
    "zh-CN": "🇨🇳 简体中文",
    "zh-Hant": "🇹🇼 繁體中文",
    "ja-JP": "🇯🇵 日本語",
    "ko-KR": "🇰🇷 한국어",
    "Martian": "Martian",
    "🤪": "🤪",
}


def locale_label(locale: str) -> str:
    return LOCALE_NAMES.get(locale, locale)


lang_markup = pyrogram.types.InlineKeyboardMarkup(
    [
        [
            pyrogram.types.InlineKeyboardButton(
                locale_label(locale),
                callback_data=f"lang/{locale}",
            )
            for locale in locales[i : i + 4]
        ]
        for i in range(0, len(locales), 4)
    ]
)


@Client.on_message(pyrogram.filters.command("lang") & pyrogram.filters.private, group=0)
async def change_user_lang(client: Client, message: pyrogram.types.Message):
    await message.reply(
        text=i18n.t("bot.msg.lang_select_private"),
        reply_markup=lang_markup,
    )


@Client.on_message(pyrogram.filters.command("lang") & pyrogram.filters.group, group=0)
async def change_group_lang(client: Client, message: pyrogram.types.Message):
    user = message.sender_chat or message.from_user
    chat = message.chat
    if not user or not chat:
        return
    if not await common.can_user_manage_bot_in_chat(user, chat):
        chat_config = await database.get_chat_config(chat)
        lang = chat_config.lang
    chat_config = await database.get_chat_config(chat)
    lang = chat_config.lang
    if not await common.can_user_manage_bot_in_chat(user, chat, "change_info"):
        await message.reply(
            text=i18n.t("bot.msg.no_permission_group", locale=lang),
        )
        return
    await message.reply(
        text=i18n.t("bot.msg.lang_select_group", locale=lang),
        reply_markup=lang_markup,
    )


@Client.on_callback_query(pyrogram.filters.regex("^lang/"))
async def change_lang(client: Client, callback_query: pyrogram.types.CallbackQuery):
    select_lang = str(callback_query.data).split("/")[1]
    message = callback_query.message
    if not message or not message.chat:
        return
    if message.chat.type == pyrogram.enums.ChatType.PRIVATE:
        config = await database.get_user_config(callback_query.from_user)
        config.lang = select_lang
        await database.update_user_config(callback_query.from_user.id, config)
    else:
        if not callback_query.from_user:
            return
        if not await common.can_user_manage_bot_in_chat(
            callback_query.from_user, callback_query.message.chat, "change_info"
        ):
            await callback_query.answer(
                text=i18n.t("bot.msg.no_permission_group", locale=select_lang),
                show_alert=True,
                cache_time=10,
            )
            return
        config = await database.get_chat_config(message.chat)
        config.lang = select_lang
        await database.update_chat_config(message.chat, config)
    await callback_query.edit_message_text(
        text=i18n.t("bot.msg.lang_changed", locale=select_lang).format(
            lang=locale_label(select_lang)
        )
    )
