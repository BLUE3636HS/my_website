"""お知らせ（生徒の一覧・既読、管理者・先生の送信）の画面とAPI。"""
from contextlib import closing
from csrf import is_valid_csrf
from csrf import issue_csrf_token
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from notifications import DEFAULT_NOTIFICATION_CATEGORY
from notifications import NOTIFICATION_CATEGORIES
from notifications import create_notification
from notifications import normalize_notification_category
from notifications import notification_category
from notifications import notification_now
import secrets
import sqlite3
from app_context import ctx
from fastapi import APIRouter

router = APIRouter()


def notification_csrf_token(request, key="notification_csrf_token"):
    return issue_csrf_token(request, key)


def valid_notification_csrf(request, token, key="notification_csrf_token"):
    return is_valid_csrf(request, token, key)


@router.get("/notifications", response_class=HTMLResponse)
async def NotificationList(request: Request, page: int = 1, tab: str = DEFAULT_NOTIFICATION_CATEGORY):
    user_id = request.session.get("user_id")
    page = max(1, page)
    page_size = 20
    tab = normalize_notification_category(tab)
    category_where = NOTIFICATION_CATEGORIES[tab]["where"]
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        total = db.execute(
            f"SELECT COUNT(*) FROM notification WHERE recipient_user_id = ? AND {category_where}",
            (user_id,)
        ).fetchone()[0]
        notifications = db.execute(f"""
            SELECT id, title, body, sender_name, is_read, created_at
            FROM notification WHERE recipient_user_id = ? AND {category_where}
            ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
        """, (user_id, page_size, (page - 1) * page_size)).fetchall()
        tabs = []
        for key, category in NOTIFICATION_CATEGORIES.items():
            unread = db.execute(
                f"SELECT COUNT(*) FROM notification WHERE recipient_user_id = ? AND is_read = 0 AND {category['where']}",
                (user_id,)
            ).fetchone()[0]
            tabs.append({"key": key, "label": category["label"], "unread": unread})
    return ctx.templates.TemplateResponse(request=request, name="notifications.html", context={
        "request": request, "user_id": user_id, "notifications": notifications,
        "page": page, "has_previous": page > 1,
        "has_next": page * page_size < total,
        "tab": tab, "tab_label": NOTIFICATION_CATEGORIES[tab]["label"], "tabs": tabs,
        "tab_unread": next(item["unread"] for item in tabs if item["key"] == tab),
        "csrf_token": notification_csrf_token(request)
    })


@router.get("/notifications/{notification_id}", response_class=HTMLResponse)
async def NotificationDetail(request: Request, notification_id: int):
    user_id = request.session.get("user_id")
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        notification = db.execute("""
            SELECT * FROM notification WHERE id = ? AND recipient_user_id = ?
        """, (notification_id, user_id)).fetchone()
        if notification is None:
            raise HTTPException(status_code=404, detail="通知が見つかりません。")
        if not notification["is_read"]:
            read_at = notification_now()
            db.execute("""
                UPDATE notification SET is_read = 1, read_at = ?
                WHERE id = ? AND recipient_user_id = ? AND is_read = 0
            """, (read_at, notification_id, user_id))
            db.commit()
            notification = dict(notification)
            notification["is_read"] = 1
            notification["read_at"] = read_at
    category = notification_category(notification["notification_type"])
    return ctx.templates.TemplateResponse(request=request, name="notification_detail.html", context={
        "request": request, "user_id": user_id, "notification": notification,
        "category": category, "category_label": NOTIFICATION_CATEGORIES[category]["label"]
    })


@router.post("/notifications/read-all")
async def ReadAllNotifications(request: Request, csrf_token: str = Form(...),
                               tab: str = Form(DEFAULT_NOTIFICATION_CATEGORY)):
    if not valid_notification_csrf(request, csrf_token):
        raise HTTPException(status_code=403, detail="操作を確認できませんでした。")
    user_id = request.session.get("user_id")
    tab = normalize_notification_category(tab)
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.execute(f"""
            UPDATE notification SET is_read = 1, read_at = ?
            WHERE recipient_user_id = ? AND is_read = 0
              AND {NOTIFICATION_CATEGORIES[tab]["where"]}
        """, (notification_now(), user_id))
        db.commit()
    return RedirectResponse(f"/notifications?tab={tab}", status_code=303)


@router.get("/admin/notifications", response_class=HTMLResponse)
async def AdminNotifications(request: Request, page: int = 1):
    page = max(1, page)
    page_size = 20
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        students = db.execute("SELECT id, school FROM student ORDER BY school, id").fetchall()
        schools = [row[0] for row in db.execute("SELECT DISTINCT school FROM student ORDER BY school")]
        total = db.execute("SELECT COUNT(*) FROM notification_batch").fetchone()[0]
        batches = db.execute("""
            SELECT id, created_at, sender_type, sender_id, title, body,
                   target_type, target_label, notification_count
            FROM notification_batch ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
        """, (page_size, (page - 1) * page_size)).fetchall()
        received_notifications = db.execute("""
            SELECT * FROM admin_notification
            WHERE recipient_admin_id = ? ORDER BY created_at DESC, id DESC LIMIT 20
        """, (request.session.get("admin_id"),)).fetchall()
        db.execute("UPDATE admin_notification SET is_read=1 WHERE recipient_admin_id=? AND is_read=0",
                   (request.session.get("admin_id"),))
        db.commit()
    return ctx.templates.TemplateResponse(request=request, name="admin/notifications.html", context={
        "request": request, "admin_id": request.session.get("admin_id"),
        "students": students, "schools": schools, "batches": batches,
        "received_notifications": received_notifications,
        "page": page, "has_previous": page > 1, "has_next": page * page_size < total,
        "csrf_token": notification_csrf_token(request, "admin_notification_csrf_token"),
        "notice": request.session.pop("admin_notification_notice", None)
    })


@router.post("/admin/notifications/send")
async def AdminSendNotification(
    request: Request, target_type: str = Form(...), student_id: str = Form(""),
    school: str = Form(""), title: str = Form(...), body: str = Form(...),
    csrf_token: str = Form(...)
):
    if not valid_notification_csrf(request, csrf_token, "admin_notification_csrf_token"):
        raise HTTPException(status_code=403, detail="操作を確認できませんでした。")
    clean_title, clean_body = title.strip(), body.strip()
    if not clean_title or not clean_body or len(clean_title) > 200 or len(clean_body) > 5000:
        request.session["admin_notification_notice"] = {"type": "error", "message": "タイトルは200文字、本文は5000文字以内で入力してください。"}
        return RedirectResponse("/admin/notifications", status_code=303)
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        if target_type == "student":
            clean_student_id = student_id.strip()
            recipients = [row[0] for row in db.execute("SELECT id FROM student WHERE id = ?", (clean_student_id,))]
            target_value, target_label = clean_student_id, f"個人: {clean_student_id}"
        elif target_type == "school":
            recipients = [row[0] for row in db.execute("SELECT id FROM student WHERE school = ?", (school,))]
            school_exists = db.execute("SELECT 1 FROM student WHERE school = ?", (school,)).fetchone()
            if school_exists is None:
                recipients = []
            target_value, target_label = school, f"学校: {school}"
        elif target_type == "all":
            recipients = [row[0] for row in db.execute("SELECT id FROM student")]
            target_value, target_label = None, "全生徒"
        else:
            recipients, target_value, target_label = [], None, ""
        if not recipients:
            request.session["admin_notification_notice"] = {"type": "error", "message": "送信対象が見つかりませんでした。"}
            return RedirectResponse("/admin/notifications", status_code=303)
        now = notification_now()
        admin_id = request.session.get("admin_id")
        batch_id = db.execute("""
            INSERT INTO notification_batch
                (target_type, target_value, target_label, title, body, sender_type,
                 sender_name, sender_id, notification_count, created_at)
            VALUES (?, ?, ?, ?, ?, 'admin', '管理者', ?, ?, ?)
        """, (
            target_type, target_value, target_label, clean_title, clean_body,
            admin_id, len(recipients), now
        )).lastrowid
        for recipient in recipients:
            create_notification(db, recipient, clean_title, clean_body, batch_id=batch_id)
        db.commit()
    request.session["admin_notification_notice"] = {"type": "success", "message": f"{len(recipients)}人へ通知を送信しました。"}
    request.session["admin_notification_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/admin/notifications", status_code=303)


@router.get("/teacher/notifications", response_class=HTMLResponse)
async def TeacherNotifications(request: Request, page: int = 1):
    teacher_id = request.session.get("teacher_id")
    page = max(1, page)
    page_size = 20
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        teacher = db.execute(
            "SELECT school, role FROM teacher WHERE id = ?", (teacher_id,)
        ).fetchone()
        if teacher is None:
            return RedirectResponse("/login", status_code=303)
        teacher_school = teacher[0]
        students = db.execute(
            "SELECT id FROM student WHERE school = ? ORDER BY id", (teacher_school,)
        ).fetchall()
        total = db.execute("""
            SELECT COUNT(*) FROM notification_batch
            WHERE sender_type = 'teacher' AND sender_school = ?
        """, (teacher_school,)).fetchone()[0]
        batches = db.execute("""
            SELECT id, created_at, sender_id, title, body, target_label,
                   notification_count
            FROM notification_batch
            WHERE sender_type = 'teacher' AND sender_school = ?
            ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?
        """, (teacher_school, page_size, (page - 1) * page_size)).fetchall()
        teacher_role = teacher[1]
    return ctx.templates.TemplateResponse(
        request=request,
        name="teacher/notifications.html",
        context={
            "request": request,
            "teacher_login": request.session.get("teacher_login"),
            "teacher_id": teacher_id,
            "teacher_role": teacher_role,
            "students": students,
            "batches": batches,
            "page": page,
            "has_previous": page > 1,
            "has_next": page * page_size < total,
            "csrf_token": notification_csrf_token(
                request, "teacher_notification_csrf_token"
            ),
            "notice": request.session.pop("teacher_notification_notice", None),
        }
    )


@router.post("/teacher/notifications/send")
async def TeacherSendNotification(
    request: Request,
    target_type: str = Form(...),
    student_id: str = Form(""),
    title: str = Form(...),
    body: str = Form(...),
    csrf_token: str = Form(...),
):
    if not valid_notification_csrf(
        request, csrf_token, "teacher_notification_csrf_token"
    ):
        raise HTTPException(status_code=403, detail="操作を確認できませんでした。")

    redirect = RedirectResponse("/teacher/notifications", status_code=303)
    clean_title, clean_body = title.strip(), body.strip()
    if (
        not clean_title or not clean_body
        or len(clean_title) > 200 or len(clean_body) > 5000
    ):
        request.session["teacher_notification_notice"] = {
            "type": "error",
            "message": "タイトルは200文字、本文は5000文字以内で入力してください。",
        }
        return redirect

    teacher_id = request.session.get("teacher_id")
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        teacher = db.execute(
            "SELECT school FROM teacher WHERE id = ?", (teacher_id,)
        ).fetchone()
        if teacher is None:
            return RedirectResponse("/login", status_code=303)
        teacher_school = teacher[0]

        if target_type == "student":
            clean_student_id = student_id.strip()
            recipients = [row[0] for row in db.execute(
                "SELECT id FROM student WHERE id = ? AND school = ?",
                (clean_student_id, teacher_school),
            )]
            target_value = clean_student_id
            target_label = f"個人: {clean_student_id}"
        elif target_type == "all":
            recipients = [row[0] for row in db.execute(
                "SELECT id FROM student WHERE school = ? ORDER BY id",
                (teacher_school,),
            )]
            target_value = teacher_school
            target_label = "自校の全生徒"
        else:
            recipients, target_value, target_label = [], None, ""

        if not recipients:
            request.session["teacher_notification_notice"] = {
                "type": "error",
                "message": "送信対象が見つかりませんでした。",
            }
            return redirect

        try:
            now = notification_now()
            batch_id = db.execute("""
                INSERT INTO notification_batch
                    (target_type, target_value, target_label, title, body,
                     sender_type, sender_name, notification_count, created_at,
                     sender_school, sender_id)
                VALUES (?, ?, ?, ?, ?, 'teacher', '先生', ?, ?, ?, ?)
            """, (
                target_type, target_value, target_label, clean_title, clean_body,
                len(recipients), now, teacher_school, teacher_id,
            )).lastrowid
            for recipient in recipients:
                create_notification(
                    db,
                    recipient,
                    clean_title,
                    clean_body,
                    batch_id=batch_id,
                    sender_type="teacher",
                    sender_name=f"先生: {teacher_id}",
                )
            db.commit()
        except Exception:
            db.rollback()
            raise

    request.session["teacher_notification_notice"] = {
        "type": "success",
        "message": f"{len(recipients)}人へ通知を送信しました。",
    }
    request.session["teacher_notification_csrf_token"] = secrets.token_urlsafe(32)
    return redirect
