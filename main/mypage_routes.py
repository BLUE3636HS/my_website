"""生徒のマイページ（プロフィール画像・ID/パスワード変更・追加項目・予約取消）。"""
from PIL import Image
from PIL import ImageOps
from PIL import UnidentifiedImageError
from contextlib import closing
from csrf import is_valid_csrf
from csrf import issue_csrf_token
from fastapi import File
from fastapi import Form
from fastapi import Request
from fastapi import UploadFile
from fastapi.responses import RedirectResponse
from mentor_reservations import csrf_token as mentor_csrf_token
from mypage_calendar import calendar_reservations
from notifications import create_notification
from notifications import reservation_body
from pathlib import Path
from student_custom_fields import decode_value as decode_custom_field_value
from student_custom_fields import validate_value as validate_custom_field_value
from tekne_chat import rename_student_identity
from uuid import uuid4
import bcrypt
import datetime
import io
import json
import logging
import secrets
import sqlite3
from app_context import ctx
from reservation_routes import reservation_csrf_token, valid_reservation_csrf
from fastapi import APIRouter

router = APIRouter()


def profile_image_url(filename):
    if not filename:
        return "/static/images/default_profile.svg"
    safe_name = Path(filename).name
    if safe_name != filename or not safe_name.endswith(".webp"):
        return "/static/images/default_profile.svg"
    return f"/uploads/profile/{safe_name}"


def profile_csrf_token(request):
    return issue_csrf_token(request, "profile_csrf_token")


def valid_profile_csrf(request, token):
    return is_valid_csrf(request, token, "profile_csrf_token")


def delete_profile_file(filename):
    if not filename or Path(filename).name != filename or not filename.endswith(".webp"):
        return
    target = (ctx.PROFILE_UPLOADS_DIR / filename).resolve()
    if target.parent != ctx.PROFILE_UPLOADS_DIR:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def process_profile_image(contents):
    try:
        with Image.open(io.BytesIO(contents)) as candidate:
            detected_format = candidate.format
            if candidate.width * candidate.height > ctx.PROFILE_MAX_PIXELS:
                return None, "画像の縦横サイズが大きすぎます。"
            candidate.verify()
        if detected_format not in ctx.PROFILE_ALLOWED_FORMATS:
            return None, "対応していない画像形式です。"
        with Image.open(io.BytesIO(contents)) as source:
            image = ImageOps.exif_transpose(source)
            image.load()
            if image.width < 1 or image.height < 1:
                return None, "画像ファイルを読み込めませんでした。"
            side = min(image.width, image.height)
            left = (image.width - side) // 2
            top = (image.height - side) // 2
            image = image.crop((left, top, left + side, top + side)).convert("RGBA")
            image = image.resize(ctx.PROFILE_IMAGE_SIZE, Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=88, method=6)
            return output.getvalue(), None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        return None, "画像ファイルを読み込めませんでした。"


@router.get("/mypage")
async def Mypage(request: Request):
    user_id = request.session.get("user_id")

    ctx.cursor.execute(
        """
        SELECT *
        FROM student
        WHERE id = ?
        """,
        (user_id,)
    )

    user = ctx.cursor.fetchone()
    user_school = user[2]
    current_profile_image = user[3] if len(user) > 3 else None

    calendar_now = datetime.datetime.now(ctx.JST)
    today = calendar_now.date().isoformat()
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as calendar_db:
        events = calendar_reservations(calendar_db, user_id, calendar_now)

    return ctx.templates.TemplateResponse(
        request = request,
        name = "mypage.html",
        context = {
            "request": request,
            "user_login": request.session.get("user_login"),
            "user_id": user_id,
            "user_school": user_school,
            "profile_image_url": profile_image_url(current_profile_image),
            "calendar_events": events,
            "calendar_today": today,
            "mentor_reservation_csrf_token": mentor_csrf_token(request, "mypage_mentor_csrf"),
            "mentor_reservation_notice": request.session.pop("mypage_mentor_notice", None),
            "reservation_csrf_token": reservation_csrf_token(request, "mypage_reservation_csrf_token"),
            "reservation_notice": request.session.pop("mypage_reservation_notice", None)
        }
    )


@router.get("/mypage/edit")
async def Edit(request: Request):
    user_id = request.session.get("user_id")
    ctx.cursor.execute("SELECT profile_image FROM student WHERE id = ?", (user_id,))
    row = ctx.cursor.fetchone()
    current_profile_image = row[0] if row else None
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        student = db.execute("SELECT school FROM student WHERE id = ?", (user_id,)).fetchone()
        fields = []
        if student:
            fields = db.execute("""SELECT f.*, v.value_json FROM student_custom_field f
                LEFT JOIN student_custom_field_value v ON v.field_id=f.id AND v.student_id=?
                WHERE f.school=? AND f.deleted_at IS NULL ORDER BY f.id""", (user_id, student["school"])).fetchall()
        custom_fields = []
        for field in fields:
            item = dict(field)
            item["options"] = json.loads(item["options_json"])
            item["value"] = decode_custom_field_value(item["value_json"])
            custom_fields.append(item)
    return ctx.templates.TemplateResponse(
        request = request,
        name = "mypage/edit.html",
        context = {
            "request": request,
            "user_login": request.session.get("user_login"),
            "user_id": user_id,
            "profile_image_url": profile_image_url(current_profile_image),
            "has_profile_image": bool(current_profile_image),
            "csrf_token": profile_csrf_token(request),
            "profile_notice": request.session.pop("profile_notice", None),
            "custom_fields": custom_fields,
            "custom_fields_notice": request.session.pop("custom_fields_notice", None)
        }
    )


@router.post("/mypage/edit/custom-fields")
async def SaveStudentCustomFields(request: Request, csrf_token: str = Form("")):
    user_id = request.session.get("user_id")
    if request.session.get("user_login") is not True or not user_id:
        return RedirectResponse("/login", status_code=303)
    if not valid_profile_csrf(request, csrf_token):
        request.session["custom_fields_notice"] = {"type": "error", "message": "操作を確認できませんでした。もう一度お試しください。"}
        return RedirectResponse("/mypage/edit", status_code=303)
    form = await request.form()
    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        student = db.execute("SELECT school FROM student WHERE id=?", (user_id,)).fetchone()
        if not student:
            return RedirectResponse("/login", status_code=303)
        fields = db.execute("SELECT * FROM student_custom_field WHERE school=? AND deleted_at IS NULL ORDER BY id", (student["school"],)).fetchall()
        try:
            values = []
            for row in fields:
                field = dict(row)
                field["options"] = json.loads(field["options_json"])
                raw = form.getlist(f"field_{field['id']}") if field["field_type"] == "multiselect" else form.get(f"field_{field['id']}")
                value = validate_custom_field_value(field, raw)
                values.append((user_id, field["id"], json.dumps(value, ensure_ascii=False), datetime.datetime.now(ctx.JST).isoformat()))
            db.executemany("""INSERT INTO student_custom_field_value(student_id,field_id,value_json,updated_at)
                VALUES(?,?,?,?) ON CONFLICT(student_id,field_id) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at""", values)
            db.commit()
        except ValueError as error:
            request.session["custom_fields_notice"] = {"type": "error", "message": str(error)}
            return RedirectResponse("/mypage/edit", status_code=303)
    request.session["custom_fields_notice"] = {"type": "success", "message": "追加情報を保存しました。"}
    return RedirectResponse("/mypage/edit", status_code=303)


@router.post("/mypage/edit/profile-image")
async def UpdateProfileImage(
    request: Request,
    profile_image: UploadFile = File(...),
    csrf_token: str = Form("")
):
    user_id = request.session.get("user_id")
    if request.session.get("user_login") is not True or not user_id:
        return RedirectResponse("/login", status_code=303)
    if not valid_profile_csrf(request, csrf_token):
        request.session["profile_notice"] = {"type": "error", "message": "操作を確認できませんでした。もう一度お試しください。"}
        return RedirectResponse("/mypage/edit", status_code=303)

    suffix = Path(profile_image.filename or "").suffix.lower()
    content_type = (profile_image.content_type or "").lower()
    if suffix not in ctx.PROFILE_ALLOWED_SUFFIXES or content_type not in ctx.PROFILE_ALLOWED_CONTENT_TYPES:
        request.session["profile_notice"] = {"type": "error", "message": "対応していない画像形式です。JPEG、PNG、WebPを選択してください。"}
        return RedirectResponse("/mypage/edit", status_code=303)
    contents = await profile_image.read(ctx.PROFILE_MAX_BYTES + 1)
    await profile_image.close()
    if len(contents) > ctx.PROFILE_MAX_BYTES:
        request.session["profile_notice"] = {"type": "error", "message": "ファイルサイズが5MBを超えています。"}
        return RedirectResponse("/mypage/edit", status_code=303)
    processed, error = process_profile_image(contents)
    if error:
        request.session["profile_notice"] = {"type": "error", "message": error}
        return RedirectResponse("/mypage/edit", status_code=303)

    new_filename = f"{uuid4().hex}.webp"
    final_path = ctx.PROFILE_UPLOADS_DIR / new_filename
    temporary_path = ctx.PROFILE_UPLOADS_DIR / f".{new_filename}.tmp"
    try:
        temporary_path.write_bytes(processed)
        temporary_path.replace(final_path)
        with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
            old_row = db.execute("SELECT profile_image FROM student WHERE id = ?", (user_id,)).fetchone()
            if old_row is None:
                raise RuntimeError("student not found")
            old_filename = old_row[0]
            db.execute("UPDATE student SET profile_image = ? WHERE id = ?", (new_filename, user_id))
            db.commit()
    except (OSError, sqlite3.Error, RuntimeError):
        temporary_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        request.session["profile_notice"] = {"type": "error", "message": "プロフィール画像の保存に失敗しました。"}
        return RedirectResponse("/mypage/edit", status_code=303)

    delete_profile_file(old_filename)
    request.session["profile_notice"] = {"type": "success", "message": "プロフィール画像を保存しました。"}
    request.session["profile_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/mypage/edit", status_code=303)


@router.post("/mypage/edit/profile-image/delete")
async def DeleteProfileImage(request: Request, csrf_token: str = Form("")):
    user_id = request.session.get("user_id")
    if request.session.get("user_login") is not True or not user_id:
        return RedirectResponse("/login", status_code=303)
    if not valid_profile_csrf(request, csrf_token):
        request.session["profile_notice"] = {"type": "error", "message": "操作を確認できませんでした。もう一度お試しください。"}
        return RedirectResponse("/mypage/edit", status_code=303)
    try:
        with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
            row = db.execute("SELECT profile_image FROM student WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise RuntimeError("student not found")
            old_filename = row[0]
            db.execute("UPDATE student SET profile_image = NULL WHERE id = ?", (user_id,))
            db.commit()
    except (sqlite3.Error, RuntimeError):
        request.session["profile_notice"] = {"type": "error", "message": "プロフィール画像の削除に失敗しました。"}
        return RedirectResponse("/mypage/edit", status_code=303)
    delete_profile_file(old_filename)
    request.session["profile_notice"] = {"type": "success", "message": "プロフィール画像をデフォルトに戻しました。"}
    request.session["profile_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/mypage/edit", status_code=303)


@router.post("/mypage/reservation/{reservation_id}/cancel")
async def CancelReservation(
    request: Request,
    reservation_id: int,
    csrf_token: str = Form(...)
):
    user_id = request.session.get("user_id")
    if not valid_reservation_csrf(request, csrf_token, "mypage_reservation_csrf_token"):
        request.session["mypage_reservation_notice"] = {"type": "error", "message": "操作を確認できませんでした。"}
        return RedirectResponse("/mypage", status_code=303)
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        reservation = db.execute("""
            SELECT * FROM reservation
            WHERE id = ? AND userid = ? AND status = 'active'
        """, (reservation_id, user_id)).fetchone()
        changed = False
        if reservation is not None:
            changed = db.execute(
                """
                UPDATE reservation
                SET status = 'cancelled', cancelled_at = ?,
                    cancelled_by_type = 'student', cancelled_by_id = ?
                WHERE id = ? AND userid = ? AND status = 'active'
                """,
                (datetime.datetime.now(ctx.JST).isoformat(), user_id, reservation_id, user_id)
            ).rowcount == 1
            if changed:
                create_notification(
                    db, user_id, "TEKNE工作室の予約がキャンセルされました",
                    reservation_body("tekne", reservation), "reservation_cancelled", "tekne", reservation["id"]
                )
        db.commit()
    request.session["mypage_reservation_notice"] = {
        "type": "success" if changed else "error",
        "message": "予約をキャンセルしました。" if changed else "有効な予約が見つかりませんでした。"
    }
    request.session["mypage_reservation_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/mypage", status_code=303)


@router.post("/mypage/edit/id")
async def Edit(
    request: Request,
    old_pwd: str = Form(...),
    new_id: str= Form(...)
):
    current_id = request.session.get("user_id")
    #dbからチェック
    ctx.cursor.execute(
        "SELECT * FROM student WHERE id = ?",
        (current_id,)
    )
    
    #入力情報と照合
    hashed_pwd = ctx.cursor.fetchone()
    if hashed_pwd is None:
        return {"result": False}
    else:    
        pwdcheck = bcrypt.checkpw(
            old_pwd.encode(),
            hashed_pwd[1].encode()
        )

    if pwdcheck:
        #IDがかぶっていないかチェック
        ctx.cursor.execute(
            "SELECT * FROM student WHERE id = ?",
            (new_id,)
        )

        if ctx.cursor.fetchone() != None:
            return {"result": 1}
        else:
            if(
                new_id.isascii() and
                len(new_id) > 7
            ):
                try:
                    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as identity_db:
                        identity_db.execute("BEGIN IMMEDIATE")
                        rename_student_identity(identity_db, current_id, new_id)
                        changed = identity_db.execute("UPDATE student SET id=? WHERE id=?", (new_id, current_id)).rowcount
                        if changed != 1:
                            identity_db.rollback()
                            return {"result": False}
                        identity_db.commit()
                    await ctx.tekne_chat_service.connections.close_login_id(current_id)
                    request.session["user_id"] = new_id
                    return {"result": 3}
                except Exception:
                    logging.exception("Failed to update student chat identity during ID change")
                    return {"result": False}
            else:
                return {"result": 2}
    else:
        return {"result": 0}


@router.post("/mypage/edit/pwd")
async def Edit(
    request: Request,
    old_pwd: str = Form(...),
    new_pwd: str= Form(...)
):
    current_id = request.session.get("user_id")
    #dbからチェック
    ctx.cursor.execute(
        "SELECT * FROM student WHERE id = ?",
        (current_id,)
    )
    
    #入力情報と照合
    hashed_pwd = ctx.cursor.fetchone()
    if hashed_pwd is None:
        return {"result": False}
    else:    
        pwdcheck = bcrypt.checkpw(
            old_pwd.encode(),
            hashed_pwd[1].encode()
        )

    if pwdcheck:
        if(
            new_pwd.isascii() and
            len(new_pwd) > 7 and
            any(i.isalpha() for i in new_pwd) and
            any(i.isdigit() for i in new_pwd)
        ):
            new_hashed_pwd = bcrypt.hashpw(
                new_pwd.encode(),
                bcrypt.gensalt()
            ).decode()
            ctx.cursor.execute("""
            UPDATE student
            SET pwd = ?
            WHERE id = ?
            """, (new_hashed_pwd, current_id))
            ctx.conn.commit()

            return {"result": 2}
        else:
            return {"result": 1}
    else:
        return {"result": 0}
