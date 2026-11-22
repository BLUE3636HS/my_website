"""トップと生徒ダッシュボード。"""
from announcements import active_announcements
from contextlib import closing
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from student_custom_fields import decode_value as decode_custom_field_value
import datetime
import sqlite3
from app_context import ctx
from fastapi import APIRouter

router = APIRouter()


@router.get("/", response_class = HTMLResponse)
async def Home(request: Request):
    return RedirectResponse("/dashboard", status_code=303)


@router.get("/dashboard", response_class=HTMLResponse)
async def Dashboard(request: Request):
    user_id = request.session.get("user_id")
    now = datetime.datetime.now(ctx.JST)
    today = now.date().isoformat()
    current_time = now.strftime("%H:%M")

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        student = db.execute("SELECT school FROM student WHERE id = ?", (user_id,)).fetchone()
        missing_required_fields = []
        if student:
            required_fields = db.execute("""SELECT f.id, f.label, f.field_type, v.value_json
                FROM student_custom_field f
                LEFT JOIN student_custom_field_value v ON v.field_id=f.id AND v.student_id=?
                WHERE f.school=? AND f.deleted_at IS NULL AND f.required=1 ORDER BY f.id""",
                (user_id, student[0])).fetchall()
            for field_id, label, field_type, value_json in required_fields:
                value = decode_custom_field_value(value_json)
                if value is None or value == "" or value == [] or (field_type == "checkbox" and value is not True):
                    missing_required_fields.append(label)
        next_reservation = db.execute(
            """
            SELECT day, start_time, end_time, purpose
            FROM reservation
            WHERE userid = ?
              AND status = 'active'
              AND (day > ? OR (day = ? AND end_time > ?))
            ORDER BY day ASC, start_time ASC, end_time ASC, id ASC
            LIMIT 1
            """,
            (user_id, today, today, current_time)
        ).fetchone()
        next_equipment_reservation = db.execute(
            """
            SELECT equipment, start_day, end_day, quantity
            FROM equipment_reservation
            WHERE userid = ? AND end_day >= ?
            ORDER BY
                CASE WHEN start_day <= ? THEN 0 ELSE 1 END ASC,
                start_day ASC,
                end_day ASC,
                id ASC
            LIMIT 1
            """,
            (user_id, today, today)
        ).fetchone()
        unread_notifications = db.execute(
            """
            SELECT id, title, created_at, notification_type
            FROM notification
            WHERE recipient_user_id = ? AND is_read = 0
            ORDER BY created_at DESC, id DESC
            LIMIT 5
            """,
            (user_id,)
        ).fetchall()
        announcements = active_announcements(db, audience="student")

    return ctx.templates.TemplateResponse(
        request = request,
        name = "dashboard.html",
        context = {
            "request": request,
            "user_login": request.session.get("user_login"),
            "user_id": user_id,
            "unread_notifications": unread_notifications,
            "next_reservation": next_reservation,
            "next_equipment_reservation": next_equipment_reservation,
            "missing_required_fields": missing_required_fields,
            "announcements": announcements
        }
    )
