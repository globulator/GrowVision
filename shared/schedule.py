from datetime import UTC, datetime, timedelta, tzinfo

from shared.light_cycle import is_day_phase


def compute_next_capture_at(
    last_captured_at: datetime | str | None,
    interval_hours: int = 1,
    now: datetime | None = None,
    *,
    day_start: str | None = None,
    day_end: str | None = None,
    skip_night: bool = False,
    local_tz: tzinfo | None = None,
) -> datetime:
    """Вычисляет UTC-время следующей плановой съёмки с выравниванием по ровным часам.

    Пример: если текущее время 22:12 и интервал 2 ч -> следующий кадр в 23:00, затем 01:00, 03:00.
    Если на текущем ровном часе еще не снимали (например, ровно 22:00:00 и last < 22:00:00), то 22:00:00.
    Если заданы skip_night=True, day_start и day_end, ночные слоты (по локальному времени) пропускаются.
    """
    if now is None:
        now = datetime.now(UTC)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    interval_hours = max(1, int(interval_hours))

    # Парсинг last_captured_at, если передана строка
    last_dt: datetime | None = None
    if isinstance(last_captured_at, str):
        try:
            clean_str = last_captured_at.replace("Z", "+00:00")
            last_dt = datetime.fromisoformat(clean_str)
        except (ValueError, TypeError):
            last_dt = None
    elif isinstance(last_captured_at, datetime):
        last_dt = last_captured_at

    if last_dt is not None and last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=UTC)

    # Ближайший следующий ровный час от now
    current_hour_slot = now.replace(minute=0, second=0, microsecond=0)
    if now.minute == 0 and now.second == 0 and now.microsecond == 0:
        next_hour_slot = current_hour_slot
    else:
        next_hour_slot = current_hour_slot + timedelta(hours=1)

    step = timedelta(hours=1)
    if last_dt is None:
        cand = next_hour_slot
    else:
        # Выравниваем последнюю съемку по началу часа
        last_slot = last_dt.replace(minute=0, second=0, microsecond=0)

        # Если последняя съемка была в текущем часовом слоте (или в будущем),
        # то следующий кадр строго через interval_hours от last_slot
        if last_slot >= current_hour_slot:
            cand = last_slot + timedelta(hours=interval_hours)
            step = timedelta(hours=interval_hours)
        else:
            # Если последняя съемка была раньше: проверяем шаг слотов
            slot_cand = last_slot + timedelta(hours=interval_hours)
            if slot_cand > now:
                cand = slot_cand
                step = timedelta(hours=interval_hours)
            else:
                # Если съемка была давно: берем ближайший следующий ровный час
                cand = next_hour_slot

    if skip_night and day_start and day_end:
        tz = local_tz or datetime.now().astimezone().tzinfo or UTC
        step_hours = max(1, int(step.total_seconds() // 3600))
        max_steps = max(1, (48 + step_hours - 1) // step_hours)
        checked = cand
        for _ in range(max_steps + 1):
            try:
                if is_day_phase(
                    day_start, day_end, now_time=checked.astimezone(tz).time()
                ):
                    return checked
            except (TypeError, ValueError):
                return cand
            checked += step

    return cand
