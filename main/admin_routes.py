"""管理者のダッシュボード・マイページ・アカウント管理。"""
from contextlib import closing
from fastapi import Form
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from mentor_reservations import mentor_image_url
from mypage_calendar import admin_calendar_reservations
from school_registration import initialize_teacher_roles
from staff_dashboard import admin_dashboard_summary
from tekne_chat import revoke_student_identity
from urllib.parse import urlencode
import bcrypt
import datetime
import secrets
import sqlite3
from app_context import ctx
from equipment_routes import load_schools
from fastapi import APIRouter

router = APIRouter()


@router.get("/admin", response_class=HTMLResponse)
async def AdminDashboard(request: Request):
    if request.session.get("admin_login") is not True:
        return RedirectResponse("/admin/login", status_code=303)
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        summary = admin_dashboard_summary(db)
    return ctx.templates.TemplateResponse(request=request, name="admin/dashboard.html", context={
        "request": request, "admin_id": request.session.get("admin_id"), "summary": summary,
    })


@router.get("/admin/mypage", response_class=HTMLResponse)
async def AdminMypage(request: Request):
    if request.session.get("admin_login") is not True:
        return RedirectResponse("/admin/login", status_code=303)
    admin_id = request.session.get("admin_id")
    now = datetime.datetime.now(ctx.JST)
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        events = admin_calendar_reservations(db, now)
        db.row_factory = sqlite3.Row
        profile = db.execute(
            "SELECT display_name, description, is_published, profile_image FROM mentor_profile WHERE admin_id = ?",
            (admin_id,),
        ).fetchone()
        profile = dict(profile) if profile is not None else None
    return ctx.templates.TemplateResponse(request=request, name="admin/mypage.html", context={
        "request": request, "admin_id": admin_id, "mentor_profile": profile,
        "mentor_image_url": mentor_image_url(profile["profile_image"] if profile else None),
        "calendar_events": events, "calendar_today": now.date().isoformat(),
    })


@router.get("/admin/accounts", response_class=HTMLResponse)
async def AdminAccountsPage(request: Request, type: str = "student", school: str = None):
    if request.session.get("admin_login") != True:
        return RedirectResponse("/admin/login", status_code=303)

    account_type = type if type in ("student", "teacher") else "student"
    schools = load_schools()
    selected_school = school if school in schools else None
    table_name = "student" if account_type == "student" else "teacher"

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table_name})").fetchall()}
        last_access_column = "last_access_at" if "last_access_at" in columns else "NULL"
        if account_type == "student":
            query = f"SELECT rowid, id, school, name, furigana, {last_access_column} FROM student"
        else:
            role_column = "role" if "role" in columns else "'teacher'"
            query = f"SELECT rowid, id, school, {role_column}, {last_access_column} FROM teacher"
        params = ()
        if selected_school:
            query += " WHERE school = ?"
            params = (selected_school,)
        query += " ORDER BY id ASC, rowid ASC"
        accounts = db.execute(query, params).fetchall()

    csrf_token = request.session.get("account_csrf_token")
    if not csrf_token:
        csrf_token = secrets.token_urlsafe(32)
        request.session["account_csrf_token"] = csrf_token

    school_query = urlencode({"school": selected_school}) if selected_school else ""

    return ctx.templates.TemplateResponse(
        request=request,
        name="admin/accounts.html",
        context={
            "request": request,
            "admin_id": request.session.get("admin_id"),
            "account_type": account_type,
            "accounts": accounts,
            "schools": schools,
            "selected_school": selected_school,
            "school_query": school_query,
            "csrf_token": csrf_token,
            "notice": request.session.pop("account_notice", None)
        }
    )


@router.post("/admin/accounts/delete")
async def AdminDeleteAccount(
    request: Request,
    account_type: str = Form(...),
    account_rowid: int = Form(...),
    account_id: str = Form(...),
    admin_id: str = Form(...),
    admin_password: str = Form(...),
    csrf_token: str = Form(...),
    return_school: str = Form("")
):
    if request.session.get("admin_login") != True:
        return RedirectResponse("/admin/login", status_code=303)

    safe_type = account_type if account_type in ("student", "teacher") else "student"
    schools = load_schools()
    safe_school = return_school if return_school in schools else None
    redirect_params = {"type": safe_type}
    if safe_school:
        redirect_params["school"] = safe_school
    redirect_url = "/admin/accounts?" + urlencode(redirect_params)

    session_token = request.session.get("account_csrf_token", "")
    if not session_token or not secrets.compare_digest(csrf_token, session_token):
        request.session["account_notice"] = {
            "type": "error",
            "message": "セッションを確認できませんでした。もう一度お試しください。"
        }
        return RedirectResponse(redirect_url, status_code=303)

    if account_type not in ("student", "teacher"):
        request.session["account_notice"] = {
            "type": "error",
            "message": "削除対象の種類が正しくありません。"
        }
        return RedirectResponse(redirect_url, status_code=303)

    session_admin_id = request.session.get("admin_id")
    authenticated = False

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        try:
            admin = db.execute(
                "SELECT pwd FROM admin WHERE id = ? AND deleted_at IS NULL",
                (session_admin_id,)
            ).fetchone()

            if admin_id == session_admin_id and admin is not None:
                try:
                    authenticated = bcrypt.checkpw(
                        admin_password.encode(),
                        admin[0].encode()
                    )
                except ValueError:
                    authenticated = False

            if not authenticated:
                request.session["account_notice"] = {
                    "type": "error",
                    "message": "管理者IDまたはパスワードが正しくありません。"
                }
                return RedirectResponse(redirect_url, status_code=303)

            table_name = "student" if account_type == "student" else "teacher"
            target = db.execute(
                f"SELECT id FROM {table_name} WHERE rowid = ? AND id = ?",
                (account_rowid, account_id)
            ).fetchone()

            if target is None:
                request.session["account_notice"] = {
                    "type": "error",
                    "message": "削除対象のアカウントが見つかりませんでした。"
                }
                return RedirectResponse(redirect_url, status_code=303)

            db.execute(
                "BEGIN IMMEDIATE"
            )
            if account_type == "student":
                revoke_student_identity(db, account_id)
            db.execute(
                f"DELETE FROM {table_name} WHERE rowid = ? AND id = ?",
                (account_rowid, account_id)
            )
            db.commit()
        except sqlite3.Error:
            db.rollback()
            raise

    if account_type == "student":
        await ctx.tekne_chat_service.connections.close_login_id(account_id)

    account_label = "生徒" if account_type == "student" else "先生"
    request.session["account_notice"] = {
        "type": "success",
        "message": f"{account_label}アカウント「{account_id}」を削除しました。"
    }
    request.session["account_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse(redirect_url, status_code=303)


@router.post("/admin/accounts/teacher-role")
async def AdminUpdateTeacherRole(
    request: Request,
    account_rowid: int = Form(...),
    account_id: str = Form(...),
    role: str = Form(...),
    csrf_token: str = Form(...),
    return_school: str = Form(""),
):
    if request.session.get("admin_login") != True:
        return RedirectResponse("/admin/login", status_code=303)

    schools = load_schools()
    safe_school = return_school if return_school in schools else None
    redirect_params = {"type": "teacher"}
    if safe_school:
        redirect_params["school"] = safe_school
    redirect_url = "/admin/accounts?" + urlencode(redirect_params)
    session_token = request.session.get("account_csrf_token", "")
    if not session_token or not secrets.compare_digest(csrf_token, session_token):
        request.session["account_notice"] = {
            "type": "error",
            "message": "セッションを確認できませんでした。もう一度お試しください。",
        }
        return RedirectResponse(redirect_url, status_code=303)
    if role not in ("teacher", "super_teacher"):
        request.session["account_notice"] = {
            "type": "error",
            "message": "指定された階級が正しくありません。",
        }
        return RedirectResponse(redirect_url, status_code=303)

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        try:
            initialize_teacher_roles(db)
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute(
                "UPDATE teacher SET role = ? WHERE rowid = ? AND id = ?",
                (role, account_rowid, account_id),
            )
            if updated.rowcount != 1:
                db.rollback()
                request.session["account_notice"] = {
                    "type": "error",
                    "message": "変更対象の先生アカウントが見つかりませんでした。",
                }
                return RedirectResponse(redirect_url, status_code=303)
            db.commit()
        except sqlite3.Error:
            db.rollback()
            request.session["account_notice"] = {
                "type": "error",
                "message": "階級を更新できませんでした。",
            }
            return RedirectResponse(redirect_url, status_code=303)

    request.session["account_notice"] = {
        "type": "success",
        "message": f"先生アカウント「{account_id}」の階級を更新しました。",
    }
    request.session["account_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse(redirect_url, status_code=303)
