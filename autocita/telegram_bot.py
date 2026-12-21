"""Telegram bot: the /start conversation that collects personal data and booking
preferences (spec steps 1-3) and saves them to the database."""

import html
import logging
import re
import warnings

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from autocita import db
from autocita.config import Config
from autocita.offices import OFFICES
from autocita.search import SearchManager
from autocita.validation import (
    normalize,
    parse_date,
    parse_dni,
    parse_email,
    parse_name,
)

logger = logging.getLogger("autocita.telegram")

# The conversation tracks state per user and chat, not per message; that's what we
# want for the inline buttons too, so silence PTB's warning about it.
warnings.filterwarnings(
    "ignore", message=".*CallbackQueryHandler", category=PTBUserWarning
)

(
    ASK_REUSE,
    FIRST_NAME,
    LAST_NAME,
    DNI,
    EMAIL,
    OFFICE_LIST,
    INIT_DATE,
    END_DATE,
    STRATEGY,
) = range(9)

DATE_EXAMPLE = "DD/MM/YYYY"

STRATEGY_LABELS = {
    db.Strategy.OFFICE_PRIORITY: "🏢 A more preferred office",
    db.Strategy.DATE_PRIORITY: "📅 An earlier date",
    db.Strategy.OFFICE_AND_DATE_PRIORITY: "🏢📅 A more preferred office, same day or earlier",
}

# "Jefatura Provincial de Tráfico de Madrid" -> "Madrid", for the buttons
OFFICE_PREFIX = re.compile(
    r"^(Jefatura Provincial|Jefatura Local|Oficina Local) de Tráfico de ", re.IGNORECASE
)
OFFICE_SHORT_NAMES = {
    office_id: OFFICE_PREFIX.sub("", name) for office_id, name in OFFICES.items()
}
# Button order: alphabetical, ignoring accents
OFFICE_BUTTON_ORDER = sorted(
    OFFICE_SHORT_NAMES, key=lambda office_id: normalize(OFFICE_SHORT_NAMES[office_id])
)


# ---------------------------------------------------------------------------- #
#                                    Helpers                                   #
# ---------------------------------------------------------------------------- #


def _office_list_text(office_ids: list[int]) -> str:
    return "\n".join(
        f"{position}. {html.escape(OFFICES[office_id])}"
        for position, office_id in enumerate(office_ids, start=1)
    )


def _personal_data_text(user: db.User) -> str:
    return (
        f"• Name: <b>{html.escape(user.first_name)} {html.escape(user.last_name)}</b>\n"
        f"• DNI/NIE: <b>{html.escape(user.dni)}</b>\n"
        f"• Email: <b>{html.escape(user.email)}</b>"
    )


def _office_picker_markup(selected: list[int]) -> InlineKeyboardMarkup:
    """A button per office (numbered once picked, in pick order) plus Done."""
    buttons = []
    for office_id in OFFICE_BUTTON_ORDER:
        label = OFFICE_SHORT_NAMES[office_id]
        if office_id in selected:
            label = f"✅ {selected.index(office_id) + 1}. {label}"
        buttons.append(
            InlineKeyboardButton(label, callback_data=f"office:toggle:{office_id}")
        )
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("✔️ Done", callback_data="office:done")])
    return InlineKeyboardMarkup(rows)


def _office_picker_text(selected: list[int]) -> str:
    text = (
        "Now, <b>which offices</b> would you accept?\n\n"
        "Tap them <b>in order of preference</b>, most preferred first. "
        "Tap a selected office again to remove it. Tap <b>Done</b> when you're finished."
    )
    if selected:
        text += f"\n\n<b>Your offices, by priority:</b>\n{_office_list_text(selected)}"
    return text


# ---------------------------------------------------------------------------- #
#                            Step 1: initialization                            #
# ---------------------------------------------------------------------------- #


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    user = db.get_user(update.effective_user.id)

    if user:
        await update.effective_message.reply_text(
            "Welcome back! Do you want to use the personal data you entered last time?\n\n"
            f"{_personal_data_text(user)}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Yes, use it", callback_data="reuse:yes"),
                        InlineKeyboardButton(
                            "No, enter new data", callback_data="reuse:no"
                        ),
                    ]
                ]
            ),
        )
        return ASK_REUSE

    await update.effective_message.reply_text(
        "Hi! I look for DGT appointments and book one for you.\n\n"
        "First I need the personal data the DGT asks for when booking. "
        "You can send /cancel at any time.\n\n"
        "What's your <b>first name</b>?",
        parse_mode=ParseMode.HTML,
    )
    return FIRST_NAME


async def reuse_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    if query.data == "reuse:yes":
        await query.edit_message_text(
            f"Using your saved personal data:\n\n"
            f"{_personal_data_text(db.get_user(update.effective_user.id))}",
            parse_mode=ParseMode.HTML,
        )
        return await ask_offices(update, context)

    await query.edit_message_text("OK, let's enter new personal data.")
    await update.effective_chat.send_message(
        "What's your <b>first name</b>?", parse_mode=ParseMode.HTML
    )
    return FIRST_NAME


# ---------------------------------------------------------------------------- #
#                          Step 2: personal data intake                        #
# ---------------------------------------------------------------------------- #


async def first_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["first_name"] = parse_name(update.message.text)
    except ValueError as error:
        await update.message.reply_text(f"{error} What's your first name?")
        return FIRST_NAME
    await update.message.reply_text(
        "What's your <b>last name</b>? Send both last names if you have two.",
        parse_mode=ParseMode.HTML,
    )
    return LAST_NAME


async def last_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["last_name"] = parse_name(update.message.text)
    except ValueError as error:
        await update.message.reply_text(f"{error} What's your last name?")
        return LAST_NAME
    await update.message.reply_text(
        "What's your <b>DNI or NIE</b>? (e.g. 12345678Z or X1234567L)",
        parse_mode=ParseMode.HTML,
    )
    return DNI


async def dni(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["dni"] = parse_dni(update.message.text)
    except ValueError as error:
        await update.message.reply_text(str(error))
        return DNI
    await update.message.reply_text(
        "What's your <b>email</b>? The DGT sends the appointment confirmation there.",
        parse_mode=ParseMode.HTML,
    )
    return EMAIL


async def email(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["email"] = parse_email(update.message.text)
    except ValueError as error:
        await update.message.reply_text(f"{error} Please send it again.")
        return EMAIL

    user = db.User(
        telegram_id=update.effective_user.id,
        first_name=context.user_data["first_name"],
        last_name=context.user_data["last_name"],
        dni=context.user_data["dni"],
        email=context.user_data["email"],
    )
    db.save_user(user)
    logger.info("Saved personal data for user %s", user.telegram_id)

    await update.message.reply_text(
        f"Saved your personal data:\n\n{_personal_data_text(user)}",
        parse_mode=ParseMode.HTML,
    )
    return await ask_offices(update, context)


# ---------------------------------------------------------------------------- #
#                         Step 3: booking data intake                          #
# ---------------------------------------------------------------------------- #


async def ask_offices(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["office_ids"] = []
    await update.effective_chat.send_message(
        _office_picker_text([]),
        parse_mode=ParseMode.HTML,
        reply_markup=_office_picker_markup([]),
    )
    return OFFICE_LIST


async def office_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Tap the offices in the list above, then tap Done.")
    return OFFICE_LIST


async def office_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    selected: list[int] = context.user_data["office_ids"]

    if query.data == "office:done":
        if not selected:
            await query.answer("Pick at least one office first.", show_alert=True)
            return OFFICE_LIST
        await query.answer()
        await query.edit_message_text(
            f"<b>Your offices, by priority:</b>\n{_office_list_text(selected)}",
            parse_mode=ParseMode.HTML,
        )
        await update.effective_chat.send_message(
            f"What's the <b>earliest date</b> you'd accept? ({DATE_EXAMPLE}, "
            "or <i>today</i>)",
            parse_mode=ParseMode.HTML,
        )
        return INIT_DATE

    office_id = int(query.data.removeprefix("office:toggle:"))
    if office_id in selected:
        selected.remove(office_id)
        await query.answer(f"Removed {OFFICE_SHORT_NAMES[office_id]}")
    else:
        selected.append(office_id)
        await query.answer(f"Added {OFFICE_SHORT_NAMES[office_id]} as #{len(selected)}")

    await query.edit_message_text(
        _office_picker_text(selected),
        parse_mode=ParseMode.HTML,
        reply_markup=_office_picker_markup(selected),
    )
    return OFFICE_LIST


async def init_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip().lower()
    try:
        value = db.today() if text in ("today", "hoy") else parse_date(text)
    except ValueError as error:
        await update.message.reply_text(str(error))
        return INIT_DATE
    if value < db.today():
        await update.message.reply_text(
            "That date has already passed. Please send another."
        )
        return INIT_DATE

    context.user_data["init_date"] = value
    await update.message.reply_text(
        f"And the <b>latest date</b> you'd accept? ({DATE_EXAMPLE})",
        parse_mode=ParseMode.HTML,
    )
    return END_DATE


async def end_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        value = parse_date(update.message.text)
    except ValueError as error:
        await update.message.reply_text(str(error))
        return END_DATE
    start_date = context.user_data["init_date"]
    if value < start_date:
        await update.message.reply_text(
            f"It can't be before the earliest date ({start_date:%d/%m/%Y}). "
            "Please send another."
        )
        return END_DATE

    context.user_data["end_date"] = value
    return await check_existing_appointment(update, context)


# ---------------------------------------------------------------------------- #
#                       Step 4: existing appointment check                     #
# ---------------------------------------------------------------------------- #


def _appointment_text(appointment: db.Appointment) -> str:
    return (
        f"<b>{appointment.date:%d/%m/%Y}</b> at <b>{appointment.time:%H:%M}</b>, "
        f"{html.escape(OFFICES.get(appointment.office_id, f'office {appointment.office_id}'))}"
    )


async def check_existing_appointment(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    existing = db.get_upcoming_appointment(update.effective_user.id)
    if not existing:
        return await save_request(update, context, strategy=None)

    await update.effective_chat.send_message(
        f"You already have an appointment: {_appointment_text(existing)}.\n\n"
        "I'll only replace it with a better one. What should <b>better</b> mean?\n\n"
        "🏢 <b>A more preferred office</b>, on any date in your range\n"
        "📅 <b>An earlier date</b>, at any of your offices\n"
        "🏢📅 <b>Both</b>: a more preferred office on the same day or earlier",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(label, callback_data=f"strategy:{strategy}")]
                for strategy, label in STRATEGY_LABELS.items()
            ]
        ),
    )
    return STRATEGY


async def strategy_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    strategy = db.Strategy(query.data.removeprefix("strategy:"))
    await query.edit_message_text(
        f"Looking for: <b>{html.escape(STRATEGY_LABELS[strategy])}</b>",
        parse_mode=ParseMode.HTML,
    )
    return await save_request(update, context, strategy=strategy)


async def strategy_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Please tap one of the options above.")
    return STRATEGY


async def save_request(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    strategy: db.Strategy | None,
) -> int:
    request = db.create_booking_request(
        telegram_id=update.effective_user.id,
        office_ids=context.user_data["office_ids"],
        init_date=context.user_data["init_date"],
        end_date=context.user_data["end_date"],
        strategy=strategy,
    )
    logger.info(
        "Saved booking request %s for user %s (strategy %s)",
        request.id,
        request.telegram_id,
        strategy,
    )
    context.user_data.clear()

    summary = (
        "Saved your booking preferences:\n\n"
        f"<b>Offices, by priority:</b>\n{_office_list_text(request.office_ids)}\n\n"
        f"<b>Dates:</b> {request.init_date:%d/%m/%Y} to {request.end_date:%d/%m/%Y}"
    )
    if strategy:
        summary += f"\n<b>Looking for:</b> {html.escape(STRATEGY_LABELS[strategy])}"
    search: SearchManager = context.bot_data["search"]
    search.start(request)
    await update.effective_chat.send_message(
        summary + "\n\n🔎 <b>Searching.</b> I'll check the DGT site every "
        f"{search.wait_minutes} minutes and message you when I find an appointment. "
        "Send /stop to stop.",
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


# ---------------------------------------------------------------------------- #
#                                Other handlers                                #
# ---------------------------------------------------------------------------- #


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.effective_message.reply_text("Cancelled. Send /start to begin again.")
    return ConversationHandler.END


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    search: SearchManager = context.bot_data["search"]
    if search.stop(update.effective_user.id):
        await update.effective_message.reply_text(
            "Stopped searching. Send /start to search again."
        )
    else:
        await update.effective_message.reply_text("I wasn't searching for you.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    lines = []
    appointment = db.get_upcoming_appointment(telegram_id)
    if appointment:
        lines.append(f"📌 Your appointment: {_appointment_text(appointment)}")
    request = db.get_active_booking_request(telegram_id)
    if request and context.bot_data["search"].is_searching(telegram_id):
        lines.append(
            "🔎 <b>Searching</b> for an appointment from "
            f"{request.init_date:%d/%m/%Y} to {request.end_date:%d/%m/%Y} at:\n"
            f"{_office_list_text(request.office_ids)}"
        )
        if request.strategy:
            lines.append(
                f"Looking for: {html.escape(STRATEGY_LABELS[request.strategy])}"
            )
    else:
        lines.append("I'm not searching for you. Send /start to search.")
    await update.effective_message.reply_text(
        "\n\n".join(lines), parse_mode=ParseMode.HTML
    )


async def unexpected_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await update.effective_message.reply_text("Send /start to look for an appointment.")


async def expired_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer(
        "This button has expired. Send /start to begin again.", show_alert=True
    )


async def check_allowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reject updates from users not in TELEGRAM_ALLOWED_IDS (if it's set)."""
    allowed_ids = context.bot_data["config"].telegram_allowed_ids
    user = update.effective_user
    if not allowed_ids or (user and user.id in allowed_ids):
        return

    logger.warning("Rejected update from user %s", user.id if user else None)
    if update.callback_query:
        await update.callback_query.answer("You're not allowed to use this bot.")
    elif update.effective_message and user:
        await update.effective_message.reply_text(
            f"You're not allowed to use this bot. Your Telegram user ID is {user.id}."
        )
    raise ApplicationHandlerStop


async def log_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Error while handling an update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        await update.effective_chat.send_message(
            "Something went wrong. Please try again, or send /start to begin again."
        )


async def post_init(application: Application) -> None:
    await application.bot.set_my_commands(
        [
            BotCommand("start", "Search for an appointment"),
            BotCommand("status", "Show your search and appointment"),
            BotCommand("stop", "Stop searching"),
            BotCommand("cancel", "Cancel what you're doing"),
        ]
    )
    application.bot_data["search"].resume_all()


async def post_shutdown(application: Application) -> None:
    await application.bot_data["search"].shutdown()


def build_application(config: Config) -> Application:
    application = (
        Application.builder()
        .token(config.telegram_bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["config"] = config
    application.bot_data["search"] = SearchManager(
        application, config.availability_check_wait_time_minutes
    )

    text = filters.TEXT & ~filters.COMMAND
    conversation = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            ASK_REUSE: [
                CallbackQueryHandler(reuse_answer, pattern=r"^reuse:(yes|no)$")
            ],
            FIRST_NAME: [MessageHandler(text, first_name)],
            LAST_NAME: [MessageHandler(text, last_name)],
            DNI: [MessageHandler(text, dni)],
            EMAIL: [MessageHandler(text, email)],
            OFFICE_LIST: [
                MessageHandler(text, office_text),
                CallbackQueryHandler(
                    office_button, pattern=r"^office:(toggle:\d+|done)$"
                ),
            ],
            INIT_DATE: [MessageHandler(text, init_date)],
            END_DATE: [MessageHandler(text, end_date)],
            STRATEGY: [
                CallbackQueryHandler(
                    strategy_answer,
                    pattern=rf"^strategy:({'|'.join(db.Strategy)})$",
                ),
                MessageHandler(text, strategy_text),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        # /start in the middle of the conversation starts it over
        allow_reentry=True,
    )

    # Group -1 runs before everything else and stops unauthorized updates
    application.add_handler(TypeHandler(Update, check_allowed), group=-1)
    application.add_handler(conversation)
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CommandHandler("stop", stop))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CallbackQueryHandler(expired_button))
    application.add_handler(MessageHandler(filters.ALL, unexpected_message))
    application.add_error_handler(log_error)
    return application
