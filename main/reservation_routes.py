"""部屋（工房）予約の画面とAPI、管理者の予約枠設定・予約管理。"""
from admin_management import require_super_admin
from contextlib import closing
from csrf import is_valid_csrf
from csrf import issue_csrf_token
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from notifications import create_notification
from notifications import reservation_body
from urllib.parse import urlencode
import datetime
import secrets
import sqlite3
from app_context import ctx
from fastapi import APIRouter

router = APIRouter()


RESERVATION_OPEN_MINUTES = 9 * 60


RESERVATION_CLOSE_MINUTES = 22 * 60


RESERVATION_MAX_MINUTES = 180


def reservation_csrf_token(request, key="reservation_csrf_token"):
    return issue_csrf_token(request, key)


def valid_reservation_csrf(request, token, key="reservation_csrf_token"):
    return is_valid_csrf(request, token, key)


def reservation_time_to_minutes(value):
    parsed = datetime.datetime.strptime(value, "%H:%M").time()
    return parsed.hour * 60 + parsed.minute


def reservation_minutes_to_time(value):
    return f"{value // 60:02d}:{value % 60:02d}"


def reservation_slot_range(start_time, end_time):
    start_minutes = reservation_time_to_minutes(start_time)
    end_minutes = reservation_time_to_minutes(end_time)
    return [
        reservation_minutes_to_time(value)
        for value in range(start_minutes, end_minutes, 30)
    ]


def reservation_slot_summary(db, day, admin_id=None, student_id=None):
    configured_slots = {
        row[0] for row in db.execute(
        """
        SELECT start_time
        FROM reservation_available_slot
        WHERE day = ?
        """,
        (day,)
        ).fetchall()
    }
    active_reservations = db.execute(
        """
        SELECT userid, start_time, end_time, people_count
        FROM reservation
        WHERE day = ? AND status = 'active'
        """,
        (day,)
    ).fetchall()
    reservation_counts = {
        reservation_minutes_to_time(value): 0
        for value in range(RESERVATION_OPEN_MINUTES, RESERVATION_CLOSE_MINUTES, 30)
    }
    reservation_people_counts = dict.fromkeys(reservation_counts, 0)
    own_reserved_slots = set()
    for userid, start_time, end_time, people_count in active_reservations:
        for slot_time in reservation_slot_range(start_time, end_time):
            if slot_time in reservation_counts:
                reservation_counts[slot_time] += 1
                reservation_people_counts[slot_time] += int(people_count)
                if student_id and userid == student_id:
                    own_reserved_slots.add(slot_time)
    now = datetime.datetime.now(ctx.JST)
    target_date = datetime.date.fromisoformat(day)
    result = []
    for value in range(RESERVATION_OPEN_MINUTES, RESERVATION_CLOSE_MINUTES, 30):
        start_time = reservation_minutes_to_time(value)
        end_time = reservation_minutes_to_time(value + 30)
        capacity = 1 if start_time in configured_slots else 0
        reserved = reservation_counts[start_time]
        remaining = capacity
        slot_start = datetime.datetime.combine(
            target_date, datetime.time(value // 60, value % 60), tzinfo=ctx.JST
        )
        closed = slot_start < now
        if closed:
            state = "closed"
        elif capacity == 0:
            state = "unset"
        else:
            state = "available"
        result.append({
            "start_time": start_time,
            "end_time": end_time,
            "capacity": capacity,
            "reserved": reserved,
            "reserved_people": reservation_people_counts[start_time],
            "own_reserved": start_time in own_reserved_slots,
            "remaining": remaining,
            "own": start_time in configured_slots,
            "state": state
        })
    return result


@router.get("/reservation", response_class = HTMLResponse)
async def ReservationPage(request: Request, day: str = None):
    today = datetime.datetime.now(ctx.JST).date()
    initial_day = ""
    if day:
        try:
            selected_day = datetime.date.fromisoformat(day)
        except ValueError:
            selected_day = None
        if selected_day is not None and selected_day >= today:
            initial_day = selected_day.isoformat()

    return ctx.templates.TemplateResponse(
        request = request,
        name = "reservation.html",
        context = {
            "request": request,
            "today": today.isoformat(),
            "initial_day": initial_day,
            "csrf_token": reservation_csrf_token(request),
            "user_login": request.session.get("user_login"),
            "user_id": request.session.get("user_id")
        }
    )


@router.get("/reservation/available-days")
async def ReservationAvailableDays(month: str):
    try:
        month_start = datetime.date.fromisoformat(f"{month}-01")
    except ValueError:
        raise HTTPException(status_code=400, detail="年月が正しくありません。")
    if month_start.month == 12:
        month_end = datetime.date(month_start.year + 1, 1, 1)
    else:
        month_end = datetime.date(month_start.year, month_start.month + 1, 1)
    today = datetime.datetime.now(ctx.JST).date()
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        candidate_days = [
            row[0] for row in db.execute(
                """
                SELECT DISTINCT day FROM reservation_available_slot
                WHERE day >= ? AND day < ? AND day >= ?
                AND admin_id NOT IN (SELECT id FROM admin WHERE deleted_at IS NOT NULL)
                ORDER BY day
                """,
                (month_start.isoformat(), month_end.isoformat(), today.isoformat())
            ).fetchall()
        ]
        available_days = []
        for day in candidate_days:
            if any(slot["state"] == "available" for slot in reservation_slot_summary(db, day)):
                available_days.append(day)
    return {"month": month, "available_days": available_days}


@router.get("/reservation/availability")
async def ReservationAvailability(request: Request, day: str):
    try:
        target_date = datetime.date.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=400, detail="日付が正しくありません。")

    now = datetime.datetime.now(ctx.JST)
    if target_date < now.date():
        raise HTTPException(status_code=400, detail="過去の日付は選択できません。")

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        slots = reservation_slot_summary(
            db, target_date.isoformat(), student_id=request.session.get("user_id")
        )
    return {"day": target_date.isoformat(), "slots": slots}


@router.get("/reservation/{year}/{month}/{day}", response_class = HTMLResponse)
async def ReservationLegacyDate(request: Request, year: int, month: int, day: int):
    try:
        target_date = datetime.date(year, month, day)
    except ValueError:
        raise HTTPException(status_code = 404, detail = "Not Found")

    if target_date < datetime.datetime.now(ctx.JST).date():
        raise HTTPException(status_code = 404, detail = "Not Found")
    return RedirectResponse(
        f"/reservation?{urlencode({'day': target_date.isoformat()})}",
        status_code=303
    )


@router.get("/admin/reservation-schedule", response_class=HTMLResponse)
async def AdminReservationSchedule(request: Request, day: str = None):
    today = datetime.datetime.now(ctx.JST).date()
    try:
        selected_day = datetime.date.fromisoformat(day) if day else today
    except ValueError:
        selected_day = today
    if selected_day < today:
        selected_day = today
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        require_super_admin(db, request)
        slots = reservation_slot_summary(db, selected_day.isoformat())
    return ctx.templates.TemplateResponse(
        request=request,
        name="admin/reservation_schedule.html",
        context={
            "request": request,
            "admin_id": request.session.get("admin_id"),
            "today": today.isoformat(),
            "selected_day": selected_day.isoformat(),
            "slots": slots,
            "csrf_token": reservation_csrf_token(request, "admin_reservation_schedule_csrf_token"),
            "notice": request.session.pop("admin_reservation_schedule_notice", None)
        }
    )


@router.get("/admin/reservation-schedule/availability")
async def AdminReservationScheduleAvailability(request: Request, day: str):
    try:
        target_date = datetime.date.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=400, detail="日付が正しくありません。")
    if target_date < datetime.datetime.now(ctx.JST).date():
        raise HTTPException(status_code=400, detail="過去の日付は選択できません。")
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        require_super_admin(db, request)
        slots = reservation_slot_summary(db, target_date.isoformat())
    return {"day": target_date.isoformat(), "slots": slots}


@router.post("/admin/reservation-schedule")
async def UpdateAdminReservationSchedule(
    request: Request,
    day: str = Form(...),
    action: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    csrf_token: str = Form(...)
):
    redirect_url = f"/admin/reservation-schedule?{urlencode({'day': day})}"
    notice_key = "admin_reservation_schedule_notice"
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as auth_db:
        require_super_admin(auth_db, request)
    if not valid_reservation_csrf(request, csrf_token, "admin_reservation_schedule_csrf_token"):
        request.session[notice_key] = {"type": "error", "message": "操作を確認できませんでした。ページを再読み込みしてください。"}
        return RedirectResponse(redirect_url, status_code=303)
    start_minutes = -1
    end_minutes = -1
    try:
        target_date = datetime.date.fromisoformat(day)
        start_minutes = reservation_time_to_minutes(start_time)
        end_minutes = reservation_time_to_minutes(end_time)
    except ValueError:
        target_date = None
    valid_range = (
        target_date is not None and target_date >= datetime.datetime.now(ctx.JST).date()
        and action in {"add", "delete"}
        and RESERVATION_OPEN_MINUTES <= start_minutes < end_minutes <= RESERVATION_CLOSE_MINUTES
        and start_minutes % 30 == 0 and end_minutes % 30 == 0
    )
    if valid_range and target_date == datetime.datetime.now(ctx.JST).date():
        selected_start = datetime.datetime.combine(
            target_date,
            datetime.time(start_minutes // 60, start_minutes % 60),
            tzinfo=ctx.JST
        )
        valid_range = selected_start >= datetime.datetime.now(ctx.JST)
    if not valid_range:
        request.session[notice_key] = {"type": "error", "message": "日付または時間帯が正しくありません。"}
        return RedirectResponse(redirect_url, status_code=303)

    slot_times = reservation_slot_range(start_time, end_time)
    now_text = datetime.datetime.now(ctx.JST).isoformat()
    try:
        with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
            db.execute("BEGIN IMMEDIATE")
            existing = {
                row[0] for row in db.execute(
                    f"""
                    SELECT start_time FROM reservation_available_slot
                    WHERE day = ?
                      AND start_time IN ({','.join('?' for _ in slot_times)})
                    """,
                    (day, *slot_times)
                ).fetchall()
            }
            if action == "add":
                if existing:
                    raise ValueError("選択範囲には、すでに予約可能時間が含まれています。")
                db.executemany(
                    """
                    INSERT INTO reservation_available_slot
                        (admin_id, day, start_time, end_time, created_at, updated_at)
                    VALUES ('system', ?, ?, ?, ?, ?)
                    """,
                    [
                        (day, slot_time,
                         reservation_minutes_to_time(reservation_time_to_minutes(slot_time) + 30),
                         now_text, now_text)
                        for slot_time in slot_times
                    ]
                )
                success_message = "予約可能時間を追加しました。"
            else:
                if not existing:
                    raise ValueError("選択範囲に予約可能時間がありません。")
                db.execute(
                    f"""
                    DELETE FROM reservation_available_slot
                    WHERE day = ?
                      AND start_time IN ({','.join('?' for _ in slot_times)})
                    """,
                    (day, *slot_times)
                )
                success_message = "予約可能時間を削除しました。"
            db.commit()
        request.session[notice_key] = {"type": "success", "message": success_message}
        request.session["admin_reservation_schedule_csrf_token"] = secrets.token_urlsafe(32)
    except (sqlite3.Error, ValueError) as error:
        request.session[notice_key] = {"type": "error", "message": str(error) or "時間帯を更新できませんでした。"}
    return RedirectResponse(redirect_url, status_code=303)






@router.get("/admin/reservation", response_class=HTMLResponse)
async def AdminReservationPage(request: Request, start_day: str = None, end_day: str = None):
    if request.session.get("admin_login") != True:
        return RedirectResponse("/admin/login", status_code=303)

    if start_day and end_day:
        ctx.cursor.execute("""
            SELECT id, userid, day, start_time, end_time, purpose, status,
                   cancelled_at, cancelled_by_type, cancelled_by_id
            FROM reservation
            WHERE day >= ? AND day <= ?
            ORDER BY day ASC, start_time ASC, id ASC
        """, (start_day, end_day))
    else:
        ctx.cursor.execute("""
            SELECT id, userid, day, start_time, end_time, purpose, status,
                   cancelled_at, cancelled_by_type, cancelled_by_id
            FROM reservation
            ORDER BY day DESC, start_time ASC, id ASC
        """)
    reservations = ctx.cursor.fetchall()

    return ctx.templates.TemplateResponse(
        request=request,
        name="admin/reservation.html",
        context={
            "request": request,
            "admin_id": request.session.get("admin_id"),
            "reservations": reservations,
            "start_day": start_day,
            "end_day": end_day,
            "csrf_token": reservation_csrf_token(request, "admin_reservation_csrf_token"),
            "notice": request.session.pop("admin_reservation_notice", None)
        }
    )


@router.post("/admin/reservation/{reservation_id}/cancel")
async def AdminCancelReservation(
    request: Request,
    reservation_id: int,
    csrf_token: str = Form(...)
):
    if not valid_reservation_csrf(request, csrf_token, "admin_reservation_csrf_token"):
        request.session["admin_reservation_notice"] = {"type": "error", "message": "操作を確認できませんでした。"}
        return RedirectResponse("/admin/reservation", status_code=303)
    now_text = datetime.datetime.now(ctx.JST).isoformat()
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        reservation = db.execute(
            "SELECT * FROM reservation WHERE id = ? AND status = 'active'",
            (reservation_id,)
        ).fetchone()
        changed = db.execute(
            """
            UPDATE reservation
            SET status = 'cancelled', cancelled_at = ?,
                cancelled_by_type = 'admin', cancelled_by_id = ?
            WHERE id = ? AND status = 'active'
            """,
            (now_text, request.session.get("admin_id"), reservation_id)
        ).rowcount
        if changed and reservation is not None:
            create_notification(
                db, reservation["userid"], "TEKNE工作室の予約がキャンセルされました",
                reservation_body("tekne", reservation), "reservation_cancelled", "tekne", reservation_id
            )
        db.commit()
    request.session["admin_reservation_notice"] = {
        "type": "success" if changed else "error",
        "message": "予約をキャンセルしました。" if changed else "有効な予約が見つかりませんでした。"
    }
    request.session["admin_reservation_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/admin/reservation", status_code=303)


@router.post("/reservation/date")
async def ReservationDate(
    request: Request,
    day: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    purpose: str = Form(...),
    people_count: str = Form(...),
    csrf_token: str = Form(...)
):
    if not valid_reservation_csrf(request, csrf_token):
        return JSONResponse(
            {"result": False, "message": "操作を確認できませんでした。ページを再読み込みしてください。"},
            status_code=403
        )
    try:
        if not people_count.isascii() or not people_count.isdecimal():
            raise ValueError
        people_count_value = int(people_count)
        if people_count_value < 1:
            raise ValueError
    except (AttributeError, ValueError):
        return JSONResponse(
            {"result": False, "message": "利用人数は1以上の整数で入力してください。"},
            status_code=400
        )
    try:
        reservation_day = datetime.date.fromisoformat(day)
        parsed_start = datetime.datetime.strptime(start_time, "%H:%M").time()
        parsed_end = datetime.datetime.strptime(end_time, "%H:%M").time()
    except ValueError:
        return JSONResponse(
            {"result": False, "message": "予約日時が正しくありません。"},
            status_code=400
        )

    reservation_start = datetime.datetime.combine(reservation_day, parsed_start, tzinfo=ctx.JST)
    reservation_end = datetime.datetime.combine(reservation_day, parsed_end, tzinfo=ctx.JST)
    duration_minutes = int((reservation_end - reservation_start).total_seconds() // 60)
    if (
        reservation_start < datetime.datetime.now(ctx.JST) or
        duration_minutes <= 0 or
        duration_minutes > 180 or
        duration_minutes % 30 != 0 or
        parsed_start.minute not in (0, 30) or
        parsed_end.minute not in (0, 30) or
        parsed_start < datetime.time(9, 0) or
        parsed_end > datetime.time(22, 0)
    ):
        return JSONResponse(
            {"result": False, "message": "予約時間は当日以降の9:00〜22:00から、30分単位・3時間以内で選択してください。"},
            status_code=400
        )

    if not purpose.strip():
        return JSONResponse(
            {"result": False, "message": "使用目的を入力してください。"},
            status_code=400
        )

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.execute("BEGIN IMMEDIATE")
        configured_slots = {
            row[0] for row in db.execute(
                "SELECT start_time FROM reservation_available_slot WHERE day = ?",
                (reservation_day.isoformat(),)
            ).fetchall()
        }
        required_slots = reservation_slot_range(start_time, end_time)
        if any(slot_time not in configured_slots for slot_time in required_slots):
            db.rollback()
            return JSONResponse(
                {"result": False, "message": "選択した時間帯は予約可能時間外です。空き状況を更新してください。"},
                status_code=409
            )

        overlap = db.execute("""
            SELECT 1 FROM reservation
            WHERE userid = ? AND day = ? AND status = 'active'
              AND start_time < ? AND end_time > ?
            LIMIT 1
        """, (request.session.get("user_id"), reservation_day.isoformat(), end_time, start_time)).fetchone()
        if overlap:
            db.rollback()
            return JSONResponse(
                {"result": False, "message": "同じ時間帯にすでに予約があります。"},
                status_code=409
            )

        reservation_id = db.execute(
            """
            INSERT INTO reservation
                (userid, day, start_time, end_time, purpose, people_count, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'active', ?)
            """,
            (
                request.session.get("user_id"),
                reservation_day.isoformat(),
                start_time,
                end_time,
                purpose.strip(),
                str(people_count_value),
                datetime.datetime.now(ctx.JST).isoformat()
            )
        ).lastrowid
        create_notification(
            db, request.session.get("user_id"), "TEKNE工作室の予約を受け付けました",
            reservation_body("tekne", {
                "day": reservation_day.isoformat(), "start_time": start_time,
                "end_time": end_time, "purpose": purpose.strip(),
                "people_count": people_count_value
            }), "reservation_created", "tekne", reservation_id
        )
        db.commit()

    return {"result": True, "message": "予約が完了しました。マイページで予約を確認できます。"}
