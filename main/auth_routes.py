"""ログイン・ログアウト・新規登録の画面とAPI。"""
from contextlib import closing
from fastapi import Form
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from school_registration import register_school_student
from school_registration import register_school_teacher
from starlette.concurrency import run_in_threadpool
from tekne_chat import create_chat_session
from tekne_chat import revoke_chat_session
import bcrypt
import datetime
import logging
import sqlite3
from app_context import ctx
from fastapi import APIRouter

router = APIRouter()


@router.get("/login")
async def Login(request: Request):
    return ctx.templates.TemplateResponse(
        request = request,
        name = "login.html",
        context = {
            "request": request,
            "user_login": request.session.get("user_login"),
            "user_id": request.session.get("user_id")
        }
    )


@router.get("/admin/login", response_class=HTMLResponse)
async def AdminLoginPage(request: Request):
    if request.session.get("admin_login") == True:
        return RedirectResponse("/admin", status_code=303)
    return ctx.templates.TemplateResponse(
        request=request,
        name="admin/login.html",
        context={"request": request, "notice": request.session.pop("admin_password_notice", None)}
    )


@router.post("/admin/login")
async def AdminLogin(
    request: Request,
    id: str = Form(...),
    pwd: str = Form(...)
):
    ctx.cursor.execute("SELECT pwd, session_version, must_change_password FROM admin WHERE id = ? AND deleted_at IS NULL", (id,))
    admin = ctx.cursor.fetchone()

    try:
        authenticated = admin is not None and bcrypt.checkpw(pwd.encode(), admin[0].encode())
    except ValueError:
        authenticated = False
    if not authenticated:
        return ctx.templates.TemplateResponse(
            request=request,
            name="admin/login.html",
            context={"request": request, "error": "ID またはパスワードが正しくありません。"},
            status_code=401
        )

    # Student and teacher sessions can coexist with the admin session. Replace
    # only prior admin credentials when switching administrator accounts.
    for key in (
        "admin_login", "admin_id", "admin_session_version", "admin_time",
        "admin_password_notice",
    ):
        request.session.pop(key, None)
    request.session["admin_login"] = True
    request.session["admin_id"] = id
    request.session["admin_session_version"] = admin[1]
    request.session["admin_time"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if admin[2]:
        return RedirectResponse("/admin/first-password", status_code=303)
    return RedirectResponse("/admin", status_code=303)


@router.get("/admin/logout")
async def AdminLogout(request: Request):
    request.session.pop("admin_login", None)
    request.session.pop("admin_id", None)
    request.session.pop("admin_time", None)
    return RedirectResponse("/admin/login", status_code=303)


@router.get("/registration")
async def Registration(request: Request):
    return ctx.templates.TemplateResponse(
        request = request,
        name = "registration.html",
        context = {
            "request": request
        }
    )


@router.get("/school-registration")
async def SchoolRegistration(request: Request):
    return ctx.templates.TemplateResponse(
        request=request,
        name="school_registration.html",
        context={"request": request},
    )


@router.get("/logout")
async def Logout(request: Request):
    role = request.query_params.get("role")
    if role == "teacher":
        for key in ("teacher_login", "teacher_id", "teacher_time"):
            request.session.pop(key, None)
        target = "/dashboard" if request.session.get("user_login") is True else "/login"
        return RedirectResponse(target, status_code=303)
    if role == "student":
        chat_token = request.session.get("tekne_chat_session")
        try:
            revoke_chat_session(ctx.DATABASE_PATH, chat_token)
            await ctx.tekne_chat_service.connections.close_session(chat_token)
        except sqlite3.Error:
            logging.exception("Failed to revoke TEKNE chat session during logout")
        for key in ("user_login", "user_id", "user_time", "tekne_chat_session"):
            request.session.pop(key, None)
        target = "/teacher" if request.session.get("teacher_login") is True else "/login"
        return RedirectResponse(target, status_code=303)
    chat_token = request.session.get("tekne_chat_session")
    try:
        revoke_chat_session(ctx.DATABASE_PATH, chat_token)
        await ctx.tekne_chat_service.connections.close_session(chat_token)
    except sqlite3.Error:
        logging.exception("Failed to revoke TEKNE chat session during logout")
    request.session.pop("user_login", None)
    request.session.pop("user_id", None)
    request.session.pop("user_time", None)
    request.session.pop("tekne_chat_session", None)
    request.session.pop("teacher_login", None)
    request.session.pop("teacher_id", None)
    request.session.pop("teacher_time", None)
    return ctx.templates.TemplateResponse(
        request = request,
        name = "logout.html"
    )


@router.get("/reset")
async def Reset(request: Request):
    request.session["teacher_login"] = False
    request.session["user_login"] = False


@router.get("/session")
async def Session(request: Request):
    return request.session


@router.post("/login")
async def Login(
    request: Request,
    type: str = Form(...),
    id: str = Form(...),
    pwd: str = Form(...)
):
    if type == "student":
        #dbからチェック
        ctx.cursor.execute(
            "SELECT * FROM student WHERE id = ?",
            (id,)
        )
        
        #入力情報と照合
        hashed_pwd = ctx.cursor.fetchone()
        if hashed_pwd is None:
            return {"result": False}
        else:    
            pwdcheck = bcrypt.checkpw(
                pwd.encode(),
                hashed_pwd[1].encode()
            )

        if pwdcheck:
            with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
                db.execute("UPDATE student SET last_access_at = ? WHERE id = ?", (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), id))
                db.commit()
            chat_token = request.session.get("tekne_chat_session")
            revoke_chat_session(ctx.DATABASE_PATH, chat_token)
            await ctx.tekne_chat_service.connections.close_session(chat_token)
            request.session["user_login"] = True
            request.session["user_id"] = id
            request.session["user_time"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            request.session["tekne_chat_session"] = create_chat_session(ctx.DATABASE_PATH, id)
            return {"result": True}
        else:
            return {"result": False}
    
    elif type == "teacher":
        #dbからチェック
        ctx.cursor.execute(
            "SELECT * FROM teacher WHERE id = ?",
            (id,)
        )
        
        #入力情報と照合
        hashed_pwd = ctx.cursor.fetchone()
        if hashed_pwd is None:
            return {"result": False}
        else:    
            pwdcheck = bcrypt.checkpw(
                pwd.encode(),
                hashed_pwd[1].encode()
            )

        if pwdcheck:
            with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
                db.execute("UPDATE teacher SET last_access_at = ? WHERE id = ?", (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), id))
                db.commit()
            request.session["teacher_login"] = True
            request.session["teacher_id"] = id
            request.session["teacher_time"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return {"result": True}
        else:
            return {"result": False}


@router.post("/registration")
async def Registration(
    request: Request,
    type: str = Form(...),
    id: str = Form(""),
    pwd: str = Form(""),
    school_id: str = Form(""),
    email: str = Form("")
):
    #生徒用
    if type == "student":
        # メールはUIだけで受け取り保存しない。将来有効化する際は正規化と一意制約を追加する。
        return {"result": 3, "message": "未実装の機能です"}
    #先生用
    elif type == "teacher":
        source_ip = request.client.host if request.client else "unknown"
        result = await run_in_threadpool(
            register_school_teacher,
            ctx.DATABASE_PATH,
            id,
            pwd,
            school_id,
            source_ip,
        )
        if result == "created":
            return {"result": 0, "message": "登録しました"}
        if result == "duplicate":
            return {"result": 2, "message": "そのIDはすでに使用されています。"}
        if result == "rate_limited":
            return JSONResponse(status_code=429, content={"result": 1, "message": "時間をおいて再度お試しください。"})
        if result == "unavailable":
            return JSONResponse(status_code=500, content={"result": 1, "message": "登録できませんでした。時間をおいて再度お試しください。"})
        return JSONResponse(status_code=400, content={"result": 1, "message": "ID・パスワード・学校コードを確認してください。"})


@router.post("/school-registration")
async def SchoolRegistrationPost(
    request: Request,
    id: str = Form(...),
    pwd: str = Form(...),
    school_id: str = Form(...),
    name: str = Form(...),
    furigana: str = Form(...),
):
    source_ip = request.client.host if request.client else "unknown"
    result = await run_in_threadpool(
        register_school_student,
        ctx.DATABASE_PATH,
        id,
        pwd,
        school_id,
        source_ip,
        name,
        furigana,
    )
    if result == "created":
        return {"result": 0, "message": "登録しました"}
    if result == "rate_limited":
        return JSONResponse(
            status_code=429,
            content={"result": 1, "message": "時間をおいて再度お試しください。"},
        )
    if result == "duplicate":
        return JSONResponse(
            status_code=409,
            content={"result": 2, "message": "そのIDはすでに使用されています。"},
        )
    if result == "unavailable":
        return JSONResponse(
            status_code=500,
            content={"result": 1, "message": "登録できませんでした。時間をおいて再度お試しください。"},
        )
    return JSONResponse(
        status_code=400,
        content={"result": 1, "message": "入力内容を確認してください。"},
    )
