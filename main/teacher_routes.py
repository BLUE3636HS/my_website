"""先生画面（ダッシュボード・アカウント一覧・機能設定・追加項目・ID/パスワード変更）。"""
from announcements import active_announcements
from contextlib import closing
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from school_features import FEATURES as STUDENT_FEATURES
from school_features import FEATURE_KEYS as STUDENT_FEATURE_KEYS
from school_features import school_feature_settings
from school_registration import initialize_teacher_roles
from staff_dashboard import INACTIVE_DAYS
from staff_dashboard import login_status
from staff_dashboard import teacher_dashboard_summary
from student_custom_fields import FIELD_TYPES as STUDENT_CUSTOM_FIELD_TYPES
from student_custom_fields import decode_value as decode_custom_field_value
from student_custom_fields import validate_definition as validate_custom_field_definition
import bcrypt
import datetime
import json
import math
import secrets
import sqlite3
from app_context import ctx
from fastapi import APIRouter

router = APIRouter()


@router.get("/teacher")
async def teacher(request: Request):
    teacher_id = request.session.get("teacher_id")

    ctx.cursor.execute("""
    SELECT *
    FROM teacher
    WHERE id = ?
    """, (teacher_id,))

    teacher_row = ctx.cursor.fetchone()
    teacher_school = teacher_row[2]
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        summary = teacher_dashboard_summary(db, teacher_school)
        announcements = active_announcements(db, audience="teacher")

    return ctx.templates.TemplateResponse(
        request = request,
        name = "teacher.html",
        context = {
            "request": request,
            "teacher_login": request.session.get("teacher_login"),
            "teacher_id": teacher_id,
            "teacher_school": teacher_school,
            "teacher_role": teacher_row[3],
            "summary": summary,
            "announcements": announcements
        }
    )


@router.get("/teacher/edit")
async def Edit(request: Request):
    teacher_id = request.session.get("teacher_id")

    ctx.cursor.execute("""
    SELECT school, role
    FROM teacher
    WHERE id = ?
    """, (teacher_id,))
    teacher = ctx.cursor.fetchone()

    return ctx.templates.TemplateResponse(
        request = request,
        name = "teacher/edit.html",
        context = {
            "request": request,
            "teacher_login": request.session.get("teacher_login"),
            "teacher_id": teacher_id,
            "teacher_school": teacher[0] if teacher else "",
            "teacher_role": teacher[1] if teacher else "teacher"
        }
    )


def _is_finite_number(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


@router.get("/teacher/accounts", response_class=HTMLResponse)
async def TeacherAccountsPage(request: Request):
    teacher_id = request.session.get("teacher_id")
    if request.session.get("teacher_login") is not True or not teacher_id:
        return RedirectResponse("/login", status_code=303)
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        teacher = db.execute(
            "SELECT school, role FROM teacher WHERE id = ?", (teacher_id,)
        ).fetchone()
        if teacher is None:
            return RedirectResponse("/login", status_code=303)
        fields = db.execute("SELECT * FROM student_custom_field WHERE school=? AND deleted_at IS NULL ORDER BY id", (teacher[0],)).fetchall()
        student_columns = {row[1] for row in db.execute("PRAGMA table_info(student)")}
        last_access_column = "last_access_at" if "last_access_at" in student_columns else "NULL"
        students = db.execute(f"SELECT id, name, furigana, {last_access_column} AS last_access_at FROM student WHERE school = ? ORDER BY id ASC, rowid ASC", (teacher[0],)).fetchall()
        values = db.execute("""SELECT v.student_id,v.field_id,v.value_json FROM student_custom_field_value v
            JOIN student s ON s.id=v.student_id JOIN student_custom_field f ON f.id=v.field_id
            WHERE s.school=? AND f.school=? AND f.deleted_at IS NULL""", (teacher[0], teacher[0])).fetchall()
        student_ids = [student["id"] for student in students]
        submissions_by_student = {student_id: [] for student_id in student_ids}
        if student_ids:
            placeholders = ",".join("?" for _ in student_ids)
            submissions = db.execute(f"""SELECT study.id, study.name, study.time, study.submission_kind,
                    study.chat_group_name, study.userid
                FROM study
                WHERE (study.submission_kind='individual' AND study.userid IN ({placeholders}))
                   OR (study.submission_kind='group' AND EXISTS (
                       SELECT 1 FROM study_submission_member member
                       WHERE member.study_id=study.id AND member.student_id_snapshot IN ({placeholders})
                   ))
                ORDER BY study.time DESC, study.id DESC""", (*student_ids, *student_ids)).fetchall()
            for submission in submissions:
                item = {"id": submission["id"], "title": submission["name"], "time": submission["time"],
                        "kind": submission["submission_kind"],
                        "group_name": submission["chat_group_name"] if submission["submission_kind"] == "group" else ""}
                if submission["submission_kind"] == "group":
                    members = db.execute("SELECT student_id_snapshot FROM study_submission_member WHERE study_id=? ORDER BY position", (submission["id"],)).fetchall()
                    for member in members:
                        if member["student_id_snapshot"] in submissions_by_student:
                            submissions_by_student[member["student_id_snapshot"]].append(item)
                elif submission["userid"] in submissions_by_student:
                    submissions_by_student[submission["userid"]].append(item)
    value_map = {(row["student_id"], row["field_id"]): decode_custom_field_value(row["value_json"]) for row in values}
    field_columns = []
    for field in fields:
        numeric_choices = []
        if field["field_type"] == "select":
            try:
                numeric_choices = json.loads(field["options_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                numeric_choices = []
        choices_are_numeric = bool(numeric_choices) and all(
            str(choice).strip() and _is_finite_number(choice) for choice in numeric_choices
        )
        field_columns.append({"id": field["id"], "label": field["label"],
                              "field_type": field["field_type"],
                              "sortable_numeric": field["field_type"] == "number" or choices_are_numeric})
    student_rows = [{"id": student["id"], "name": student["name"], "furigana": student["furigana"],
                     "values": [value_map.get((student["id"], field["id"])) for field in fields],
                     "submissions": submissions_by_student.get(student["id"], []),
                     "login": login_status(student["last_access_at"])} for student in students]
    inactive_counts = {state: sum(1 for row in student_rows if row["login"]["state"] == state)
                       for state in ("never", "stale")}
    csrf_token = request.session.setdefault("teacher_custom_fields_csrf", secrets.token_urlsafe(32))

    return ctx.templates.TemplateResponse(
        request=request,
        name="teacher/accounts.html",
        context={"request": request, "teacher_id": teacher_id, "teacher_role": teacher[1], "students": student_rows,
                 "custom_fields": fields, "field_columns": field_columns,
                 "field_types": STUDENT_CUSTOM_FIELD_TYPES, "csrf_token": csrf_token,
                 "inactive_counts": inactive_counts, "inactive_days": INACTIVE_DAYS,
                 "field_notice": request.session.pop("teacher_custom_fields_notice", None)}
    )


@router.get("/teacher/school-features", response_class=HTMLResponse)
async def TeacherSchoolFeaturesPage(request: Request):
    teacher_id = request.session.get("teacher_id")
    if request.session.get("teacher_login") is not True or not teacher_id:
        return RedirectResponse("/login", status_code=303)

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        initialize_teacher_roles(db)
        teacher = db.execute(
            "SELECT school, role FROM teacher WHERE id = ?", (teacher_id,)
        ).fetchone()
        if teacher is None:
            return RedirectResponse("/login", status_code=303)
        if teacher[1] != "super_teacher":
            raise HTTPException(status_code=403, detail="このページを利用する権限がありません。")
        school = teacher[0]
        settings = school_feature_settings(db, school)
        global_disabled = {row[0] for row in db.execute(
            "SELECT feature_key FROM global_feature_setting WHERE enabled=0"
        ).fetchall()}

    csrf_token = request.session.setdefault(
        "teacher_school_features_csrf", secrets.token_urlsafe(32)
    )
    return ctx.templates.TemplateResponse(
        request=request,
        name="teacher/school_features.html",
        context={
            "request": request,
            "teacher_id": teacher_id,
            "teacher_role": teacher[1],
            "school": school,
            "features": STUDENT_FEATURES,
            "settings": settings,
            "global_disabled": global_disabled,
            "csrf_token": csrf_token,
            "notice": request.session.pop("teacher_school_features_notice", None),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/teacher/school-features")
async def TeacherUpdateSchoolFeatures(request: Request, csrf_token: str = Form(...)):
    teacher_id = request.session.get("teacher_id")
    redirect = RedirectResponse("/teacher/school-features", status_code=303)
    if request.session.get("teacher_login") is not True or not teacher_id:
        return RedirectResponse("/login", status_code=303)

    expected = request.session.get("teacher_school_features_csrf", "")
    if not expected or not secrets.compare_digest(csrf_token, expected):
        raise HTTPException(status_code=403, detail="CSRFトークンが不正です。")

    form = await request.form()
    allowed_fields = {f"enabled:{key}" for key in STUDENT_FEATURE_KEYS}
    if any(key != "csrf_token" and key not in allowed_fields for key in form.keys()):
        raise HTTPException(status_code=400, detail="設定値が不正です。")
    for key in STUDENT_FEATURE_KEYS:
        values = form.getlist(f"enabled:{key}")
        if values not in ([], ["1"]):
            raise HTTPException(status_code=400, detail="設定値が不正です。")
    if form.getlist("csrf_token") != [csrf_token]:
        raise HTTPException(status_code=400, detail="設定値が不正です。")

    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_teacher_roles(db)
        teacher = db.execute(
            "SELECT school, role FROM teacher WHERE id = ?", (teacher_id,)
        ).fetchone()
        if teacher is None:
            db.rollback()
            return RedirectResponse("/login", status_code=303)
        if teacher[1] != "super_teacher":
            db.rollback()
            raise HTTPException(status_code=403, detail="この操作を行う権限がありません。")

        global_disabled = {row[0] for row in db.execute(
            "SELECT feature_key FROM global_feature_setting WHERE enabled=0"
        ).fetchall()}
        for feature in global_disabled:
            if form.getlist(f"enabled:{feature}"):
                db.rollback()
                raise HTTPException(status_code=400, detail="管理者が全体設定で無効にした機能は変更できません。")

        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for feature in STUDENT_FEATURE_KEYS:
            if feature in global_disabled:
                continue
            value = "1" if f"enabled:{feature}" in form else None
            db.execute(
                "INSERT INTO school_feature_setting(school,feature_key,enabled,updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(school,feature_key) DO UPDATE "
                "SET enabled=excluded.enabled,updated_at=excluded.updated_at",
                (teacher[0], feature, int(value == "1"), now),
            )
        db.commit()

    request.session["teacher_school_features_csrf"] = secrets.token_urlsafe(32)
    request.session["teacher_school_features_notice"] = "自校の機能設定を保存しました。"
    return redirect


@router.post("/teacher/accounts/custom-fields")
async def CreateStudentCustomField(request: Request, label: str = Form(""), field_type: str = Form(""),
                                   required: str = Form("0"), options: str = Form(""), csrf_token: str = Form("")):
    teacher_id = request.session.get("teacher_id")
    if request.session.get("teacher_login") is not True or not teacher_id:
        return RedirectResponse("/login", status_code=303)
    expected = request.session.get("teacher_custom_fields_csrf", "")
    if not expected or not secrets.compare_digest(csrf_token, expected):
        request.session["teacher_custom_fields_notice"] = {"type": "error", "message": "操作を確認できませんでした。再読み込みしてください。"}
        return RedirectResponse("/teacher/accounts", status_code=303)
    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
        teacher = db.execute("SELECT school FROM teacher WHERE id=?", (teacher_id,)).fetchone()
        if not teacher:
            return RedirectResponse("/login", status_code=303)
        try:
            label, field_type, required, options_list = validate_custom_field_definition(label, field_type, required, options)
        except ValueError as error:
            request.session["teacher_custom_fields_notice"] = {"type": "error", "message": str(error)}
            return RedirectResponse("/teacher/accounts", status_code=303)
        db.execute("INSERT INTO student_custom_field(school,label,field_type,required,options_json,created_at) VALUES(?,?,?,?,?,?)",
                   (teacher[0], label, field_type, required, json.dumps(options_list, ensure_ascii=False), datetime.datetime.now(ctx.JST).isoformat()))
        db.commit()
    request.session["teacher_custom_fields_notice"] = {"type": "success", "message": "項目を追加しました。"}
    return RedirectResponse("/teacher/accounts", status_code=303)


@router.post("/teacher/accounts/custom-fields/{field_id}/delete")
async def DeleteStudentCustomField(request: Request, field_id: int, csrf_token: str = Form("")):
    teacher_id = request.session.get("teacher_id")
    if request.session.get("teacher_login") is not True or not teacher_id:
        return RedirectResponse("/login", status_code=303)
    expected = request.session.get("teacher_custom_fields_csrf", "")
    if not expected or not secrets.compare_digest(csrf_token, expected):
        request.session["teacher_custom_fields_notice"] = {"type": "error", "message": "操作を確認できませんでした。再読み込みしてください。"}
        return RedirectResponse("/teacher/accounts", status_code=303)
    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
        teacher = db.execute("SELECT school FROM teacher WHERE id=?", (teacher_id,)).fetchone()
        if not teacher:
            return RedirectResponse("/login", status_code=303)
        try:
            db.execute("BEGIN IMMEDIATE")
            deleted = db.execute(
                "UPDATE student_custom_field SET deleted_at=? WHERE id=? AND school=? AND deleted_at IS NULL",
                (datetime.datetime.now(ctx.JST).isoformat(), field_id, teacher[0]),
            )
            if deleted.rowcount:
                db.execute("DELETE FROM student_custom_field_value WHERE field_id=?", (field_id,))
            db.commit()
        except sqlite3.Error:
            db.rollback()
            raise
    request.session["teacher_custom_fields_notice"] = {"type": "success", "message": "項目と保存済みの入力値を削除しました。"}
    return RedirectResponse("/teacher/accounts", status_code=303)


@router.post("/teacher/edit/id")
async def Edit(
    request: Request,
    old_id: str = Form(...),
    old_pwd: str = Form(...),
    new_id: str= Form(...)
):
    #dbからチェック
    ctx.cursor.execute(
        "SELECT * FROM teacher WHERE id = ?",
        (old_id,)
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
            "SELECT * FROM teacher WHERE id = ?",
            (new_id,)
        )

        if ctx.cursor.fetchone() != None:
            return {"result": 1}
        else:
            if(
                new_id.isascii() and
                len(new_id) > 7
            ):
                ctx.cursor.execute("""
                UPDATE teacher
                SET id = ?
                WHERE id = ?
                """, (new_id, old_id))
                ctx.conn.commit()
                request.session["teacher_id"] = new_id
                return {"result": 3}
            else:
                return {"result": 2}
    else:
        return {"result": 0}


@router.post("/teacher/edit/pwd")
async def Edit(
    request: Request,
    old_id: str = Form(...),
    old_pwd: str = Form(...),
    new_pwd: str= Form(...)
):
    #dbからチェック
    ctx.cursor.execute(
        "SELECT * FROM teacher WHERE id = ?",
        (old_id,)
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
            UPDATE teacher
            SET pwd = ?
            WHERE id = ?
            """, (new_hashed_pwd, old_id))
            ctx.conn.commit()

            return {"result": 2}
        else:
            return {"result": 1}
    else:
        return {"result": 0}
