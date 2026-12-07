"""Month navigation for custom schedule and summary ranges."""
import calendar
from datetime import date, timedelta
from types import SimpleNamespace

from bot.dispatcher import F, Router
from bot.states import DateRangeStates, ParentDateRangeStates, ManagerSummaryStates
from max_api.keyboards import btn_callback, keyboard

router = Router(name="date_picker")
MONTHS = ("январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
          "сентябрь", "октябрь", "ноябрь", "декабрь")
STATES = {"teacher": DateRangeStates, "parent": ParentDateRangeStates, "manager": ManagerSummaryStates}


def date_keyboard(role, step, day):
    first = day.replace(day=1)
    prefix = f"date:{role}:{step}"
    last = calendar.monthrange(first.year, first.month)[1]
    rows = [[btn_callback("◀", f"{prefix}:month:{first - timedelta(days=1)}"),
             btn_callback(f"{MONTHS[first.month - 1]} {first.year}", f"{prefix}:month:{first}"),
             btn_callback("▶", f"{prefix}:month:{first + timedelta(days=last)}")]]
    weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
    for week in calendar.Calendar().monthdatescalendar(first.year, first.month):
        rows.append([btn_callback(f"{weekdays[d.weekday()]} {d.day}", f"{prefix}:pick:{d}")
                     for d in week if d.month == first.month])
    return [keyboard(rows)]


@router.callback_query(F.data.startswith("date:"))
async def select_date(callback, state, db, crm, cache):
    from bot.handlers import teacher, parent, manager

    _, role, step, action, value = callback.data.split(":")
    states = STATES.get(role)
    if not states or step not in ("from", "to"):
        return
    expected = states.waiting_for_date_from if step == "from" else states.waiting_for_date_to
    if await state.get_state() != expected:
        await callback.answer("Эта дата уже выбрана или календарь закрыт.")
        return
    selected = date.fromisoformat(value)
    prompt = "Выберите начальную дату" if step == "from" else "Выберите конечную дату"
    if action == "month":
        await callback.message.edit_text(prompt, reply_markup=date_keyboard(role, step, selected))
        return
    if action != "pick":
        return
    message = SimpleNamespace(text=value, answer=callback.message.answer, from_user=callback.from_user)
    if step == "from":
        handlers = {"teacher": teacher.custom_date_to, "parent": parent.parent_schedule_date_to,
                    "manager": manager.summary_date_from}
        await handlers[role](message, state)
    else:
        handlers = {"teacher": teacher.show_custom_schedule, "parent": parent.parent_schedule_custom_show,
                    "manager": manager.summary_date_to}
        await handlers[role](message, state, db, crm, cache)
