"""Telegram bot: the /start conversation that collects personal data and booking
preferences (spec steps 1-3) and saves them to the database."""

import html
import logging
import re
import warnings
from datetime import date, time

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
    parse_time,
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
    PREFERRED_TIME,
    HAS_APPOINTMENT,
    MANUAL_OFFICE,
    MANUAL_DATE,
    MANUAL_TIME,
    STRATEGY,
) = range(14)

DATE_EXAMPLE = "DD/MM/AAAA"

STRATEGY_LABELS = {
    db.Strategy.OFFICE_PRIORITY: "🏢 Una oficina preferida",
    db.Strategy.DATE_PRIORITY: "📅 Una fecha anterior",
    db.Strategy.OFFICE_AND_DATE_PRIORITY: "🏢📅 Una oficina preferida, el mismo día o antes",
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
        f"• Nombre: <b>{html.escape(user.first_name)} {html.escape(user.last_name)}</b>\n"
        f"• DNI/NIE: <b>{html.escape(user.dni)}</b>\n"
        f"• Correo electrónico: <b>{html.escape(user.email)}</b>"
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
    rows.append([InlineKeyboardButton("✔️ Listo", callback_data="office:done")])
    return InlineKeyboardMarkup(rows)


def _single_office_markup() -> InlineKeyboardMarkup:
    """A button per office, to pick just one."""
    buttons = [
        InlineKeyboardButton(
            OFFICE_SHORT_NAMES[office_id], callback_data=f"manual_office:{office_id}"
        )
        for office_id in OFFICE_BUTTON_ORDER
    ]
    return InlineKeyboardMarkup([buttons[i : i + 2] for i in range(0, len(buttons), 2)])


def _office_picker_text(selected: list[int]) -> str:
    text = (
        "Ahora, ¿<b>qué oficinas</b> te valen?\n\n"
        "Púlsalas <b>por orden de preferencia</b>, empezando por la que más prefieras. "
        "Pulsa de nuevo una oficina elegida para quitarla. Pulsa <b>Listo</b> cuando termines."
    )
    if selected:
        text += (
            f"\n\n<b>Tus oficinas, por prioridad:</b>\n{_office_list_text(selected)}"
        )
    return text


# ---------------------------------------------------------------------------- #
#                            Step 1: initialization                            #
# ---------------------------------------------------------------------------- #


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    user = db.get_user(update.effective_user.id)

    if user:
        await update.effective_message.reply_text(
            "¡Hola de nuevo! ¿Quieres usar los datos personales que introdujiste la última vez?\n\n"
            f"{_personal_data_text(user)}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Sí, usarlos", callback_data="reuse:yes"),
                        InlineKeyboardButton(
                            "No, introducir otros", callback_data="reuse:no"
                        ),
                    ]
                ]
            ),
        )
        return ASK_REUSE

    await update.effective_message.reply_text(
        "¡Hola! Busco citas en la DGT y te reservo una.\n\n"
        "Primero necesito los datos personales que pide la DGT al reservar. "
        "Puedes enviar /cancel en cualquier momento.\n\n"
        "¿Cuál es tu <b>nombre</b>?",
        parse_mode=ParseMode.HTML,
    )
    return FIRST_NAME


async def reuse_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    if query.data == "reuse:yes":
        await query.edit_message_text(
            f"Uso tus datos personales guardados:\n\n"
            f"{_personal_data_text(db.get_user(update.effective_user.id))}",
            parse_mode=ParseMode.HTML,
        )
        return await ask_offices(update, context)

    await query.edit_message_text(
        "De acuerdo, vamos a introducir nuevos datos personales."
    )
    await update.effective_chat.send_message(
        "¿Cuál es tu <b>nombre</b>?", parse_mode=ParseMode.HTML
    )
    return FIRST_NAME


# ---------------------------------------------------------------------------- #
#                          Step 2: personal data intake                        #
# ---------------------------------------------------------------------------- #


async def first_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["first_name"] = parse_name(update.message.text)
    except ValueError as error:
        await update.message.reply_text(f"{error} ¿Cuál es tu nombre?")
        return FIRST_NAME
    await update.message.reply_text(
        "¿Cuáles son tus <b>apellidos</b>? Envía los dos si tienes dos.",
        parse_mode=ParseMode.HTML,
    )
    return LAST_NAME


async def last_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["last_name"] = parse_name(update.message.text)
    except ValueError as error:
        await update.message.reply_text(f"{error} ¿Cuáles son tus apellidos?")
        return LAST_NAME
    await update.message.reply_text(
        "¿Cuál es tu <b>DNI o NIE</b>? (por ejemplo, 12345678Z o X1234567L)",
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
        "¿Cuál es tu <b>correo electrónico</b>? La DGT envía ahí la confirmación de la cita.",
        parse_mode=ParseMode.HTML,
    )
    return EMAIL


async def email(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["email"] = parse_email(update.message.text)
    except ValueError as error:
        await update.message.reply_text(f"{error} Envíalo de nuevo, por favor.")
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
        f"He guardado tus datos personales:\n\n{_personal_data_text(user)}",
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
    await update.message.reply_text(
        "Pulsa las oficinas en la lista de arriba y después pulsa Listo."
    )
    return OFFICE_LIST


async def office_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    selected: list[int] = context.user_data["office_ids"]

    if query.data == "office:done":
        if not selected:
            await query.answer("Elige al menos una oficina primero.", show_alert=True)
            return OFFICE_LIST
        await query.answer()
        await query.edit_message_text(
            f"<b>Tus oficinas, por prioridad:</b>\n{_office_list_text(selected)}",
            parse_mode=ParseMode.HTML,
        )
        await update.effective_chat.send_message(
            f"¿Cuál es la <b>primera fecha</b> que te vale? ({DATE_EXAMPLE}, "
            "u <i>hoy</i>)",
            parse_mode=ParseMode.HTML,
        )
        return INIT_DATE

    office_id = int(query.data.removeprefix("office:toggle:"))
    if office_id in selected:
        selected.remove(office_id)
        await query.answer(f"Quitada: {OFFICE_SHORT_NAMES[office_id]}")
    else:
        selected.append(office_id)
        await query.answer(
            f"Añadida: {OFFICE_SHORT_NAMES[office_id]} (n.º {len(selected)})"
        )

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
            "Esa fecha ya ha pasado. Envía otra, por favor."
        )
        return INIT_DATE

    context.user_data["init_date"] = value
    await update.message.reply_text(
        f"¿Y la <b>última fecha</b> que te vale? ({DATE_EXAMPLE})",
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
            f"No puede ser anterior a la primera fecha ({start_date:%d/%m/%Y}). "
            "Envía otra, por favor."
        )
        return END_DATE

    context.user_data["end_date"] = value
    await update.message.reply_text(
        "¿Prefieres alguna <b>hora</b>? Si me dices una (HH:MM, por ejemplo 10:00), "
        "reservaré la hora libre más cercana a ella; si no, la primera del día.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Me da igual", callback_data="preferred_time:any")]]
        ),
    )
    return PREFERRED_TIME


async def preferred_time_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    try:
        value = parse_time(update.message.text)
    except ValueError as error:
        await update.message.reply_text(
            f"{error} O pulsa «Me da igual» en el mensaje de arriba."
        )
        return PREFERRED_TIME
    context.user_data["preferred_time"] = value
    return await check_existing_appointment(update, context)


async def preferred_time_any(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("Sin hora preferida: reservaré la primera del día.")
    return await check_existing_appointment(update, context)


# ---------------------------------------------------------------------------- #
#                       Step 4: existing appointment check                     #
# ---------------------------------------------------------------------------- #


def _appointment_text(office_id: int, day: date, slot_time: time) -> str:
    office = OFFICES.get(office_id, f"oficina {office_id}")
    return (
        f"<b>{day:%d/%m/%Y}</b> a las <b>{slot_time:%H:%M}</b>, {html.escape(office)}"
    )


async def check_existing_appointment(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    existing = db.get_upcoming_appointment(update.effective_user.id)
    if existing:
        return await ask_strategy(
            update,
            context,
            _appointment_text(existing.office_id, existing.date, existing.time),
        )

    # The bot only knows the appointments it booked: ask about others
    await update.effective_chat.send_message(
        "¿Ya tienes una <b>cita de matriculación</b> en la DGT, reservada a tu "
        "nombre por tu cuenta?\n\n"
        "Si me la dices, solo la cambiaré por una mejor (y la anularé al reservar "
        "la nueva, porque la DGT solo permite una cita pendiente).",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Sí, tengo una", callback_data="manual:yes"),
                    InlineKeyboardButton("No", callback_data="manual:no"),
                ]
            ]
        ),
    )
    return HAS_APPOINTMENT


async def has_appointment_answer(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    await query.answer()
    if query.data == "manual:no":
        await query.edit_message_text("No tienes otra cita.")
        return await save_request(update, context, strategy=None)

    await query.edit_message_text("Tienes una cita reservada por tu cuenta.")
    await update.effective_chat.send_message(
        "¿En qué <b>oficina</b> es tu cita?",
        parse_mode=ParseMode.HTML,
        reply_markup=_single_office_markup(),
    )
    return MANUAL_OFFICE


async def has_appointment_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    await update.message.reply_text("Pulsa Sí o No en el mensaje de arriba, por favor.")
    return HAS_APPOINTMENT


async def manual_office(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    office_id = int(query.data.removeprefix("manual_office:"))
    context.user_data["manual_office_id"] = office_id
    await query.edit_message_text(
        f"Oficina de tu cita: <b>{html.escape(OFFICES[office_id])}</b>",
        parse_mode=ParseMode.HTML,
    )
    await update.effective_chat.send_message(
        f"¿Qué <b>día</b> es tu cita? ({DATE_EXAMPLE})", parse_mode=ParseMode.HTML
    )
    return MANUAL_DATE


async def manual_office_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "Pulsa la oficina de tu cita en la lista de arriba."
    )
    return MANUAL_OFFICE


async def manual_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        value = parse_date(update.message.text)
    except ValueError as error:
        await update.message.reply_text(str(error))
        return MANUAL_DATE
    if value < db.today():
        await update.message.reply_text(
            "Esa fecha ya ha pasado. Envía la fecha de tu cita, por favor."
        )
        return MANUAL_DATE

    context.user_data["manual_date"] = value
    await update.message.reply_text(
        "¿A qué <b>hora</b>? (HH:MM, por ejemplo 09:30)", parse_mode=ParseMode.HTML
    )
    return MANUAL_TIME


async def manual_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        value = parse_time(update.message.text)
    except ValueError as error:
        await update.message.reply_text(str(error))
        return MANUAL_TIME

    # Saved with the request, so /cancel leaves nothing behind
    context.user_data["manual_time"] = value
    return await ask_strategy(
        update,
        context,
        _appointment_text(
            context.user_data["manual_office_id"],
            context.user_data["manual_date"],
            value,
        ),
    )


async def ask_strategy(
    update: Update, context: ContextTypes.DEFAULT_TYPE, appointment_text: str
) -> int:
    await update.effective_chat.send_message(
        f"Ya tienes una cita: {appointment_text}.\n\n"
        "Solo la cambiaré por una mejor. ¿Qué significa <b>mejor</b> para ti?\n\n"
        "🏢 <b>Una oficina preferida</b>, en cualquier fecha de tu rango\n"
        "📅 <b>Una fecha anterior</b>, en cualquiera de tus oficinas\n"
        "🏢📅 <b>Ambas</b>: una oficina preferida el mismo día o antes",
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
        f"Busco: <b>{html.escape(STRATEGY_LABELS[strategy])}</b>",
        parse_mode=ParseMode.HTML,
    )
    return await save_request(update, context, strategy=strategy)


async def strategy_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Pulsa una de las opciones de arriba, por favor.")
    return STRATEGY


async def save_request(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    strategy: db.Strategy | None,
) -> int:
    telegram_id = update.effective_user.id
    if "manual_time" in context.user_data:
        appointment = db.create_appointment(
            telegram_id,
            context.user_data["manual_office_id"],
            context.user_data["manual_date"],
            context.user_data["manual_time"],
        )
        logger.info(
            "Saved appointment %s booked by user %s", appointment.id, telegram_id
        )
    request = db.create_booking_request(
        telegram_id=update.effective_user.id,
        office_ids=context.user_data["office_ids"],
        init_date=context.user_data["init_date"],
        end_date=context.user_data["end_date"],
        strategy=strategy,
        preferred_time=context.user_data.get("preferred_time"),
    )
    logger.info(
        "Saved booking request %s for user %s (strategy %s)",
        request.id,
        request.telegram_id,
        strategy,
    )
    context.user_data.clear()

    summary = (
        "He guardado tus preferencias de cita:\n\n"
        f"<b>Oficinas, por prioridad:</b>\n{_office_list_text(request.office_ids)}\n\n"
        f"<b>Fechas:</b> del {request.init_date:%d/%m/%Y} al {request.end_date:%d/%m/%Y}"
    )
    if request.preferred_time:
        summary += f"\n<b>Hora preferida:</b> {request.preferred_time:%H:%M}"
    if strategy:
        summary += f"\n<b>Busco:</b> {html.escape(STRATEGY_LABELS[strategy])}"
    search: SearchManager = context.bot_data["search"]
    search.start(request)
    await update.effective_chat.send_message(
        summary + "\n\n🔎 <b>Buscando.</b> Consultaré la web de la DGT cada "
        f"{search.wait_minutes} minutos y, cuando encuentre una cita, la reservaré y "
        "te avisaré. "
        "Envía /stop para parar.",
        parse_mode=ParseMode.HTML,
    )
    return ConversationHandler.END


# ---------------------------------------------------------------------------- #
#                                Other handlers                                #
# ---------------------------------------------------------------------------- #


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.effective_message.reply_text(
        "Cancelado. Envía /start para empezar de nuevo."
    )
    return ConversationHandler.END


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    search: SearchManager = context.bot_data["search"]
    if search.stop(update.effective_user.id):
        await update.effective_message.reply_text(
            "He dejado de buscar. Envía /start para buscar de nuevo."
        )
    else:
        await update.effective_message.reply_text("No estaba buscando nada para ti.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    telegram_id = update.effective_user.id
    lines = []
    appointment = db.get_upcoming_appointment(telegram_id)
    if appointment:
        lines.append(
            "📌 Tu cita: "
            + _appointment_text(
                appointment.office_id, appointment.date, appointment.time
            )
        )
    request = db.get_active_booking_request(telegram_id)
    if request and context.bot_data["search"].is_searching(telegram_id):
        lines.append(
            "🔎 <b>Buscando</b> cita del "
            f"{request.init_date:%d/%m/%Y} al {request.end_date:%d/%m/%Y} en:\n"
            f"{_office_list_text(request.office_ids)}"
        )
        if request.preferred_time:
            lines.append(
                f"Hora preferida: <b>{request.preferred_time:%H:%M}</b> "
                "(o la más cercana)"
            )
        if request.strategy:
            lines.append(f"Busco: {html.escape(STRATEGY_LABELS[request.strategy])}")
    else:
        lines.append("No estoy buscando nada para ti. Envía /start para buscar.")
    await update.effective_message.reply_text(
        "\n\n".join(lines), parse_mode=ParseMode.HTML
    )


async def unexpected_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await update.effective_message.reply_text("Envía /start para buscar una cita.")


async def expired_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer(
        "Este botón ha caducado. Envía /start para empezar de nuevo.", show_alert=True
    )


async def check_allowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reject updates from users not in TELEGRAM_ALLOWED_IDS (if it's set)."""
    allowed_ids = context.bot_data["config"].telegram_allowed_ids
    user = update.effective_user
    if not allowed_ids or (user and user.id in allowed_ids):
        return

    logger.warning("Rejected update from user %s", user.id if user else None)
    if update.callback_query:
        await update.callback_query.answer("No tienes permiso para usar este bot.")
    elif update.effective_message and user:
        await update.effective_message.reply_text(
            f"No tienes permiso para usar este bot. Tu ID de usuario de Telegram es {user.id}."
        )
    raise ApplicationHandlerStop


async def log_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Error while handling an update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        await update.effective_chat.send_message(
            "Algo ha fallado. Inténtalo de nuevo o envía /start para empezar otra vez."
        )


async def post_init(application: Application) -> None:
    await application.bot.set_my_commands(
        [
            BotCommand("start", "Buscar una cita"),
            BotCommand("status", "Ver tu búsqueda y tu cita"),
            BotCommand("stop", "Dejar de buscar"),
            BotCommand("cancel", "Cancelar lo que estás haciendo"),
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
            PREFERRED_TIME: [
                CallbackQueryHandler(
                    preferred_time_any, pattern=r"^preferred_time:any$"
                ),
                MessageHandler(text, preferred_time_text),
            ],
            HAS_APPOINTMENT: [
                CallbackQueryHandler(
                    has_appointment_answer, pattern=r"^manual:(yes|no)$"
                ),
                MessageHandler(text, has_appointment_text),
            ],
            MANUAL_OFFICE: [
                CallbackQueryHandler(manual_office, pattern=r"^manual_office:\d+$"),
                MessageHandler(text, manual_office_text),
            ],
            MANUAL_DATE: [MessageHandler(text, manual_date)],
            MANUAL_TIME: [MessageHandler(text, manual_time)],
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
