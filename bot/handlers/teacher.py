"""
bot/handlers/teacher.py — расписание, отчёт, закрытие урока, ДЗ, заявка
на перенос со стороны преподавателя.

Портировано из alfacrm-bot. Изменения:
  * пункты меню («📅 Моё расписание» и т.п.) были кнопками постоянной
    reply-клавиатуры и матчились по тексту — в MAX это inline-кнопки
    меню, поэтому здесь они callback_query с data="menu:teacher:...";
  * все inline-клавиатуры собираются через max_api.keyboards;
  * message.bot.send_message(...) вызывается с именованными аргументами
    MaxBot вместо позиционных aiogram.
"""

import asyncio
import logging
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from typing import Any

import settings
from alfacrm_client import AlfaCRMClient, AlfaCRMError
from cache import LessonCache
from database import Database
from bot.formatting import (
    STATUS_CANCELLED,
    answer_blocks,
    build_schedule,
    day_header,
    esc,
    format_lesson,
    group_by_day,
    lesson_sort_key,
    parse_lesson_date,
    safe_call,
)
from bot.handlers.common import (
    fetch_lessons,
    get_lesson_snapshot,
    load_customer_map,
    manager_ids,
)
from bot.dispatcher import F, Router
from bot.date_picker import date_keyboard
from bot.fsm import FSMContext
from bot.states import DateRangeStates, HomeworkStates, TeacherTransferStates
from max_api.context import Callback, Msg
from max_api.keyboards import (
    btn_callback, keyboard as inline_keyboard, teacher_menu_keyboard,
    contact_admin_keyboard,
    homework_targets_keyboard,
    lesson_action_keyboard,
    lesson_attendance_keyboard,
    schedule_period_keyboard,
    transfer_decision_keyboard,
)

logger = logging.getLogger(__name__)
router = Router(name="teacher")


def _teacher(db: Database, max_user_id: int):
    user = db.get_user(max_user_id)
    return user if user and user["role"] == "teacher" else None


def _parse_iso(text: str):
    try:
        return datetime.strptime((text or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


# ==================== ВЫБОР ПЕРИОДА ====================

@router.callback_query(F.data == "menu:teacher:schedule")
async def teacher_schedule_menu(callback: Callback, db: Database, state: FSMContext) -> None:
    if not _teacher(db, callback.from_user.id):
        await callback.answer("❌ Только для преподавателей.")
        return
    await state.clear()
    await callback.message.answer(
        "📅 <b>Выберите период:</b>", reply_markup=schedule_period_keyboard(), parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data == "schedule:custom")
async def custom_date_from(callback: Callback, db: Database, state: FSMContext) -> None:
    if not _teacher(db, callback.from_user.id):
        await callback.answer("❌ Только для преподавателей.")
        return
    await state.set_state(DateRangeStates.waiting_for_date_from)
    await callback.message.edit_text(
        "📅 Выберите начальную дату или введите её сообщением (ГГГГ-ММ-ДД).",
        reply_markup=date_keyboard("teacher", "from", settings.today()),
    )
    await callback.answer()


@router.message(DateRangeStates.waiting_for_date_from, F.text)
async def custom_date_to(message: Msg, state: FSMContext) -> None:
    if not _parse_iso(message.text):
        await message.answer("❌ Неверный формат. Введите дату как <b>ГГГГ-ММ-ДД</b>", parse_mode="HTML")
        return
    await state.update_data(date_from=message.text.strip())
    await state.set_state(DateRangeStates.waiting_for_date_to)
    await message.answer(
        "📅 Выберите конечную дату или введите её сообщением (ГГГГ-ММ-ДД).",
        reply_markup=date_keyboard("teacher", "to", _parse_iso(message.text)),
    )


@router.message(DateRangeStates.waiting_for_date_to, F.text)
async def show_custom_schedule(
    message: Msg,
    state: FSMContext,
    db: Database,
    crm: AlfaCRMClient,
    cache: LessonCache,
) -> None:
    user = _teacher(db, message.from_user.id)
    if not user:
        await state.clear()
        return

    if not _parse_iso(message.text):
        await message.answer("❌ Неверный формат. Введите дату как <b>ГГГГ-ММ-ДД</b>", parse_mode="HTML")
        return

    data = await state.get_data()
    date_from = data.get("date_from")
    date_to = message.text.strip()
    await state.clear()

    if not date_from:
        await message.answer("❌ Начальная дата потерялась, начните заново.")
        return
    if date_to < date_from:
        date_from, date_to = date_to, date_from

    await show_schedule(message, crm, cache, user, date_from, date_to, db=db)


@router.callback_query(F.data.startswith("schedule:"))
async def handle_schedule_period(
    callback: Callback, db: Database, crm: AlfaCRMClient, cache: LessonCache
) -> None:
    user = _teacher(db, callback.from_user.id)
    if not user:
        await callback.answer("❌ Только для преподавателей.")
        return

    period = callback.data.split(":")[1]
    today = settings.today()

    if period == "today":
        date_from = date_to = today.isoformat()
    elif period == "tomorrow":
        date_from = date_to = (today + timedelta(days=1)).isoformat()
    elif period == "week":
        date_from, date_to = today.isoformat(), (today + timedelta(days=7)).isoformat()
    elif period == "month":
        date_from, date_to = today.isoformat(), (today + timedelta(days=30)).isoformat()
    else:
        await callback.answer()
        return

    await callback.answer()
    await show_schedule(callback.message, crm, cache, user, date_from, date_to, db=db)


async def show_schedule(
    message,
    crm: AlfaCRMClient,
    cache: LessonCache,
    user,
    date_from: str,
    date_to: str,
    db: Database = None,
) -> None:
    """
    Короткий период — карточки с кнопками действий.
    Длинный — сгруппированный текст: сотня сообщений подряд упирается
    в лимит MAX (2 сообщения/сек в диалог), и часть просто не доходит.
    """
    try:
        lessons = await fetch_lessons(
            crm, cache, db=db,
            teacher_id=user["crm_id"], date_from=date_from, date_to=date_to,
        )
    except AlfaCRMError as e:
        await message.answer(f"❌ Ошибка получения расписания: {esc(str(e))}", parse_mode="HTML")
        return

    if not lessons:
        hint = "" if cache.is_ready() else "\n\n<i>Кеш ещё обновляется, попробуйте через минуту.</i>"
        await message.answer(
            f"📅 Нет уроков в период с <b>{esc(date_from)}</b> по <b>{esc(date_to)}</b>{hint}",
            parse_mode="HTML",
        )
        return

    customers = await load_customer_map(crm)
    today = settings.today()

    if len(lessons) > settings.MAX_LESSON_CARDS:
        blocks = build_schedule(
            lessons,
            role="teacher",
            title=f"Расписание {date_from} – {date_to}",
            customers=customers,
            today=today,
            note="Кнопки действий доступны при выборе более короткого периода.",
        )
        await answer_blocks(message, blocks)
        return

    await message.answer(
        f"📅 <b>Расписание</b>\n"
        f"Период: {esc(date_from)} – {esc(date_to)}\n"
        f"Всего уроков: <b>{len(lessons)}</b>",
        parse_mode="HTML",
    )

    for day, day_lessons in group_by_day(lessons):
        await asyncio.sleep(settings.MAX_SEND_DELAY)
        await safe_call(lambda d=day: message.answer(day_header(d, today), parse_mode="HTML"))
        for lesson in day_lessons:
            card = format_lesson(lesson, role="teacher", customers=customers)
            # Ученики занятия: у каждого кнопки «пришёл» и «не пришёл».
            students = [
                (cid, customers.get(cid, f"ID:{cid}"))
                for cid in lesson.get("customer_ids") or []
            ]
            if students and lesson.get("id"):
                keyboard = journal_keyboard(db, lesson, students)
            elif lesson.get("id"):
                # Учеников в занятии нет — отмечать некого, но ДЗ и перенос
                # преподавателю всё равно нужны. Отметки «проведено» в этой
                # клавиатуре больше нет (см. max_api/keyboards.py).
                keyboard = lesson_action_keyboard(lesson["id"])
            else:
                keyboard = None
            await asyncio.sleep(settings.MAX_SEND_DELAY)
            await safe_call(
                lambda c=card, k=keyboard: message.answer(c, parse_mode="HTML", reply_markup=k)
            )


def journal_marks(db, lesson):
    lid = lesson["id"]
    frozen = {str(cid) for cid in lesson["customer_ids"]
              if db and db.get_freeze_for_lesson(cid, lid)}
    if int(lesson["status"]) == settings.STATUS_PLANNED:
        draft = db.attendance_draft(lid) if db else {}
        marks = {str(c): draft[str(c)] for c in lesson["customer_ids"] if str(c) in draft}
        for cid in frozen:
            marks[cid] = (0, settings.ALFACRM_REASON_EXCUSED)
    else:
        marks = {str(d["customer_id"]): (int(d["is_attend"]), d.get("reason_id"))
                 for d in AlfaCRMClient._details_of(lesson["_raw"]) if d.get("is_attend") is not None}
    return marks, frozen


def journal_keyboard(db, lesson, students):
    marks, frozen = journal_marks(db, lesson)
    present = {cid for cid, (value, _) in marks.items() if value}
    return lesson_attendance_keyboard(
        lesson["id"], students, present, set(marks) - present, frozen,
        editable=int(lesson["status"]) == settings.STATUS_PLANNED,
    )


@router.callback_query(F.data.startswith("att:") | F.data.startswith("abs:")
                       | F.data.startswith("unatt:") | F.data.startswith("unabs:")
                       | F.data.startswith("journal:") | F.data.startswith("conduct:")
                       | F.data.startswith("reason:"))
async def journal(callback, db, crm, cache):
    teacher = _teacher(db, callback.from_user.id)
    if not teacher:
        await callback.answer("Доступно только преподавателю.")
        return
    action, lid, *args = callback.data.split(":")
    lesson = await crm.get_lesson(lid)
    if not lesson or str(teacher["crm_id"]) not in map(str, lesson["teacher_ids"]):
        await callback.answer("Занятие недоступно.")
        return
    cid = args[0] if args else None
    customers = await load_customer_map(crm)
    students = [(c, customers.get(c, f"ID {c}")) for c in lesson["customer_ids"]]
    marks, frozen = journal_marks(db, lesson)
    if int(lesson["status"]) != settings.STATUS_PLANNED:
        await callback.answer("Урок уже проведён или отменён. Изменения доступны в CRM.")
    elif action == "conduct":
        if frozen and not settings.ALFACRM_REASON_EXCUSED.isdigit():
            await callback.message.answer("Для замороженного занятия настройте ALFACRM_REASON_EXCUSED.")
            return
        try:
            lesson = await crm.teach(lesson, marks)
        except AlfaCRMError as error:
            await callback.message.answer(f"Не удалось подтвердить проведение. {esc(str(error))}")
            return
        for student, name in students:
            key = str(student)
            if marks[key][0]:
                db.unmark_absent(lid, student)
            elif key not in frozen:
                db.mark_absent(lid, student, name, lesson["date"], callback.from_user.id)
            db.draft_mark(lid, student, None)
        await cache.patch_lesson(lesson["id"], lesson)
        await callback.message.answer("✅ Альфа CRM подтвердила проведение и отметки посещения.")
    elif action != "journal":
        if cid not in map(str, lesson["customer_ids"]) or cid in frozen:
            await callback.answer("Отметка недоступна.")
            return
        if action in ("abs", "reason"):
            try:
                reasons = await crm.absence_reasons()
            except AlfaCRMError as error:
                logger.warning("Не удалось загрузить причины пропуска, HTTP %s", error.status)
                await callback.message.answer("Не удалось загрузить причины пропуска. "
                                              "Черновик сохранён. Повторите позже или обратитесь к администратору.")
                return
            if not reasons:
                await callback.message.answer("Нет доступных причин пропуска. Попросите администратора указать причины филиала в ALFACRM_ABSENCE_REASONS. Черновик сохранён.")
                return
            if action == "abs":
                buttons = [[btn_callback(label, f"reason:{lid}:{cid}:{rid}")]
                           for rid, label in reasons.items()]
                buttons.append([btn_callback("Назад", f"journal:{lid}:{cid}")])
                await callback.message.edit_text("Выберите причину пропуска.", reply_markup=[inline_keyboard(buttons)])
                return
            if args[1] not in reasons:
                await callback.answer("Выберите причину заново.")
                return
            db.draft_mark(lid, cid, 0, args[1])
        else:
            db.draft_mark(lid, cid, 1 if action == "att" else None)
    prompt = ""
    if int(lesson["status"]) == settings.STATUS_PLANNED:
        prompt = "\nЧерновик. Отметьте всех и нажмите «Провести занятие» для записи в CRM."
    await callback.message.edit_text(format_lesson(lesson, role="teacher", customers=customers) + prompt,
                                     reply_markup=journal_keyboard(db, lesson, students))


# ==================== ОТЧЁТ ====================

@router.callback_query(F.data == "menu:teacher:report")
async def teacher_report(
    callback: Callback, db: Database, crm: AlfaCRMClient, cache: LessonCache
) -> None:
    user = _teacher(db, callback.from_user.id)
    if not user:
        await callback.answer("❌ Только для преподавателей.")
        return
    await callback.answer()

    today = settings.today()
    date_from = (today - timedelta(days=30)).isoformat()

    try:
        lessons = await fetch_lessons(
            crm, cache, db=db,
            teacher_id=user["crm_id"], date_from=date_from, date_to=today.isoformat(),
        )
    except AlfaCRMError as e:
        await callback.message.answer(f"❌ Ошибка: {esc(str(e))}", parse_mode="HTML")
        return

    # Отчёт строится по посещаемости, а не по отметкам «проведено»:
    # преподаватель их больше не ставит (см. close_lesson_obsolete).
    total = len(lessons)
    cancelled = sum(1 for l in lessons if l.get("status") == STATUS_CANCELLED)
    actual = [l for l in lessons if l.get("status") != STATUS_CANCELLED]
    with_hw = sum(1 for l in lessons if (l.get("homework") or "").strip())

    # Неявки лежат в БД бота (в AlfaCRM статуса «не пришёл» нет), а
    # присутствия — в самой CRM. Полная сверка присутствий за 30 дней
    # стоила бы десятков запросов к check_visits, поэтому в отчёте
    # показываем то, что считается дёшево и достоверно.
    absences = 0
    for lesson in actual:
        if lesson.get("id"):
            absences += len(db.get_absent_client_ids(lesson["id"]))

    await callback.message.answer(
        f"📊 <b>Отчёт за 30 дней</b>\n"
        f"Период: {date_from} – {today.isoformat()}\n\n"
        f"📅 <b>Всего занятий:</b> {total}\n"
        f"❌ <b>Отменено:</b> {cancelled}\n"
        f"🚫 <b>Отмечено неявок:</b> {absences}\n\n"
        f"📚 <b>С ДЗ:</b> {with_hw}\n"
        f"📝 <b>Без ДЗ:</b> {max(0, len(actual) - with_hw)}",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("close:"))
async def close_lesson_obsolete(callback: Callback, db: Database) -> None:
    if _teacher(db, callback.from_user.id):
        await callback.message.answer(
            "Откройте актуальную карточку, отметьте учеников и нажмите «Провести занятие».",
            reply_markup=teacher_menu_keyboard(),
        )


# ==================== ДОМАШНЕЕ ЗАДАНИЕ ====================

@router.callback_query(F.data.startswith("hw:"))
async def attach_hw_start(
    callback: Callback, state: FSMContext, db: Database,
    crm: AlfaCRMClient, cache: LessonCache,
) -> None:
    """
    Шаг 1: кому прикрепить ДЗ.

    Раньше ДЗ было одно на занятие. В группе дети идут разными темпами,
    поэтому теперь педагог сначала выбирает адресата: конкретного ребёнка
    или всю группу сразу. Групповой вариант стоит первым — он самый
    частый, и без него педагогу пришлось бы проходить список по одному.
    """
    if not _teacher(db, callback.from_user.id):
        await callback.answer("❌ Доступно только преподавателям.")
        return

    lesson_id = callback.data.partition(":")[2]
    if not lesson_id:
        await callback.answer("❌ Не удалось определить занятие.")
        return

    students = await _lesson_students(lesson_id, crm, cache, db)
    await callback.answer()

    if not students:
        # Учеников в занятии нет — выбирать не из кого, но ДЗ всё равно
        # можно оставить общим: состав может подтянуться позже.
        await begin_homework(callback, state, lesson_id, 0, "всей группы")
        return

    await callback.message.answer(
        "📝 <b>Кому прикрепить домашнее задание?</b>",
        parse_mode="HTML",
        reply_markup=homework_targets_keyboard(lesson_id, students),
    )


@router.callback_query(F.data.startswith("hw_all:"))
async def attach_hw_all(callback: Callback, state: FSMContext, db: Database) -> None:
    if not _teacher(db, callback.from_user.id):
        await callback.answer("❌ Доступно только преподавателям.")
        return
    lesson_id = callback.data.partition(":")[2]
    await begin_homework(callback, state, lesson_id, 0, "всей группы")


@router.callback_query(F.data.startswith("hw_one:"))
async def attach_hw_one(
    callback: Callback, state: FSMContext, db: Database,
    crm: AlfaCRMClient, cache: LessonCache,
) -> None:
    if not _teacher(db, callback.from_user.id):
        await callback.answer("❌ Доступно только преподавателям.")
        return

    # rsplit, а НЕ split: id занятия сам содержит двоеточие
    # ("hw_one:116:2026-09-01:754") — client_id всегда последний.
    rest = callback.data.partition(":")[2]
    lesson_id, _, client_raw = rest.rpartition(":")
    if not lesson_id or not client_raw.isdigit():
        await callback.answer("❌ Не удалось определить ученика.")
        return

    client_id = int(client_raw)
    students = dict(await _lesson_students(lesson_id, crm, cache, db))
    name = students.get(client_id, f"ID:{client_id}")

    await begin_homework(callback, state, lesson_id, client_id, name)


@router.callback_query(F.data == "menu:teacher:cancel")
async def teacher_cancel(callback: Callback, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Отменено")
    await callback.message.edit_text("❌ Отменено.")


async def _lesson_students(lesson_id, crm, cache, db):
    """[(client_id, имя)] по занятию — общий помощник для ДЗ и заморозки."""
    lesson = await get_lesson_snapshot(lesson_id, crm, cache, db=db)
    if not lesson:
        return []
    try:
        customers = await load_customer_map(crm)
    except Exception:
        customers = {}
    return [
        (cid, customers.get(cid, f"ID:{cid}"))
        for cid in lesson.get("customer_ids") or []
    ]


@router.callback_query(F.data == "teacher_homework")
async def homework_lessons(callback: Callback, db: Database, crm: AlfaCRMClient,
                           cache: LessonCache, state: FSMContext) -> None:
    user = _teacher(db, callback.from_user.id)
    if not user:
        await callback.answer("Только для преподавателей")
        return
    await state.clear()
    today = settings.today()
    lessons = await fetch_lessons(crm, cache, db=db, teacher_id=user["crm_id"],
                                  date_from=(today - timedelta(days=1)).isoformat(),
                                  date_to=(today + timedelta(days=7)).isoformat())
    rows = []
    for lesson in sorted(lessons, key=lesson_sort_key):
        label = " ".join(filter(None, (str(lesson.get("time_from") or lesson.get("date")),
                                       lesson.get("lesson_type_name") or lesson.get("topic"))))
        rows.append([btn_callback(label, f"hw:{lesson['id']}")])
    rows.append([btn_callback("📅 Другой период", "menu:teacher:schedule")])
    for offset in range(0, len(rows), 30):
        await callback.message.answer("Выберите занятие для ДЗ." if lessons else "На ближайшие дни занятий нет.",
                                      reply_markup=[inline_keyboard(rows[offset:offset + 30])])


async def begin_homework(callback, state, lesson_id, client_id, target):
    draft = uuid4().hex
    await state.clear()
    await state.update_data(lesson_id=lesson_id, hw_client_id=client_id, hw_target=target,
                            draft=draft, texts=[], files=[], received=[])
    await state.set_state(HomeworkStates.waiting_for_text_or_file)
    await callback.message.answer(
        f"📝 ДЗ для {esc(target)}. Пришлите текст, фотографии, видео или документы. "
        "Можно отправить несколько сообщений. Когда всё готово, нажмите «Опубликовать».",
        reply_markup=homework_draft_keyboard(draft),
    )


def homework_draft_keyboard(draft):
    return [inline_keyboard([[btn_callback("Опубликовать", f"hw_publish:{draft}"),
                              btn_callback("Отмена", f"hw_discard:{draft}")]])]


@router.message(HomeworkStates.waiting_for_text_or_file)
async def collect_homework(message: Msg, state: FSMContext) -> None:
    data = await state.get_data()
    if message.message_id and message.message_id in data["received"]:
        return
    if message.unsupported_media or message.contact or not (message.text.strip() or message.media):
        await message.answer("Не удалось распознать вложение. Можно прислать текст, фото, видео или документ.")
        return
    files = list(data["files"])
    try:
        for media in message.media:
            token = await media.delivery_token(message.bot)
            kind = {"image": "photo", "video": "video", "file": "document"}[media.kind]
            files.append((token, media.file_name, kind))
    except Exception:
        logger.exception("Не удалось подготовить вложение ДЗ")
        await message.answer("Это сообщение не добавлено. Отправьте его ещё раз.")
        return
    texts = data["texts"] + ([message.text.strip()] if message.text.strip() else [])
    await state.update_data(files=files, texts=texts, received=data["received"] + [message.message_id])
    await message.answer(f"В черновике текстов: {len(texts)}, вложений: {len(files)}. Можно добавить ещё.",
                         reply_markup=homework_draft_keyboard(data["draft"]))


@router.callback_query(HomeworkStates.waiting_for_text_or_file,
                       F.data.startswith("hw_publish:") | F.data.startswith("hw_discard:"))
async def finish_homework(callback: Callback, state: FSMContext, db: Database,
                          crm: AlfaCRMClient, cache: LessonCache) -> None:
    data = await state.get_data()
    action, draft = callback.data.split(":", 1)
    if draft != data.get("draft"):
        await callback.answer("Эта кнопка относится к другому черновику.")
        return
    if action == "hw_discard":
        await state.clear()
        await callback.message.edit_text("Черновик удалён.", reply_markup=teacher_menu_keyboard())
        return
    if not (data["files"] or data["texts"]):
        await callback.answer("Сначала добавьте текст или файл.")
        return
    teacher = _teacher(db, callback.from_user.id)
    lesson = await get_lesson_snapshot(data["lesson_id"], crm, cache, db=db)
    if not teacher or not lesson or str(teacher["crm_id"]) not in {str(cid) for cid in lesson["teacher_ids"]}:
        await callback.answer("Это занятие недоступно.")
        return
    client_id = data["hw_client_id"]
    if client_id and str(client_id) not in {str(cid) for cid in lesson["customer_ids"]}:
        await callback.answer("Ученик больше не записан на занятие.")
        return
    text = "\n".join(data["texts"])
    db.publish_homework(lesson, client_id, text, data["files"], callback.from_user.id)
    await state.clear()
    if text and not client_id:
        await cache.patch_lesson(lesson["id"], {"homework": text})
    await callback.message.edit_text(
        f"✅ ДЗ опубликовано для {esc(data['hw_target'])}. Вложений: {len(data['files'])}.",
        reply_markup=[inline_keyboard([
            [btn_callback("Ещё ДЗ на это занятие", f"hw:{lesson['id']}")],
            [btn_callback("Выбрать другое занятие", "teacher_homework"),
             btn_callback("Меню", "menu:start")],
        ])],
    )


# ==================== ЗАЯВКА НА ПЕРЕНОС ====================

@router.callback_query(F.data.startswith("transfer:"))
async def transfer_start(callback: Callback, state: FSMContext, db: Database) -> None:
    if not _teacher(db, callback.from_user.id):
        await callback.answer("❌ Доступно только преподавателям.")
        return

    lesson_id = callback.data.partition(":")[2]
    await state.update_data(lesson_id=lesson_id)
    await state.set_state(TeacherTransferStates.waiting_for_comment)
    await callback.message.answer("🔁 Напишите желаемую дату/время и причину переноса.")
    await callback.answer()


@router.message(TeacherTransferStates.waiting_for_comment, F.text)
async def transfer_finish(message: Msg, state: FSMContext, db: Database) -> None:
    user = _teacher(db, message.from_user.id)
    if not user:
        await state.clear()
        return

    data = await state.get_data()
    lesson_id = data.get("lesson_id")
    await state.clear()

    request_id = db.create_transfer_request(
        message.from_user.id, lesson_id, message.text, author_role="teacher"
    )
    sent_at = settings.now().strftime("%d.%m.%Y %H:%M")

    for manager_id in manager_ids(db):
        try:
            await safe_call(lambda mid=manager_id: message.bot.send_message(
                user_id=mid,
                text=(
                    f"🔁 <b>Заявка на перенос №{request_id}</b>\n\n"
                    f"📅 <b>Получена:</b> {sent_at}\n"
                    f"👨‍🏫 <b>Преподаватель:</b> {esc(user['full_name'])}\n"
                    f"🆔 <b>Урок ID:</b> {esc(lesson_id or '—')}\n"
                    f"💬 <b>Комментарий:</b> {esc(message.text)}"
                ),
                fmt="html",
                attachments=transfer_decision_keyboard(request_id),
            ))
        except Exception as e:
            logger.warning(f"Не удалось уведомить менеджера {manager_id}: {e}")

    await message.answer("✅ Заявка отправлена менеджеру.")
