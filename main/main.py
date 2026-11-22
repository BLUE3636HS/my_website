from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse
from template_management import create_template_router
from group_reports import build_group_report_router, run_scheduled_snapshots
from report_reviews import build_report_review_router, run_report_deadlines, run_report_reminders
from report_archive import build_report_archive_router
from workspace_frames import build_workspace_frame_router
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from contextlib import closing
from pathlib import Path

import asyncio, sqlite3, datetime
import logging
from studies import connect_studies, initialize_studies
from notifications import notification_category, notification_category_label
from mentor_inquiries import admin_unread_inquiry_count, build_router as build_mentor_inquiry_router
from mentor_reservations import build_router as build_mentor_router
from announcements import build_announcement_router, linkify, format_period
from admin_management import build_admin_router, active_admin, require_super_admin, session_secret, build_password_router
from school_features import FEATURES as STUDENT_FEATURES, build_school_feature_router, enabled_for_student, feature_for_student_path, school_feature_flags
from tekne_chat import build_tekne_chat_router, cleanup_expired_groups, revoke_chat_session
from student_custom_fields import initialize_custom_fields

from schema import initialize_database, initialize_equipment_catalog, initialize_reservation_schedule
# 機能ごとに分割したモジュール。テストや他モジュールから main.<名前> で参照できるよう再公開する。
from community import router as community_router, COMMUNITY_PAGE_SIZE, community_now, delete_community_subtrees, cleanup_deleted_community_posts, validate_community_content, community_csrf_token, valid_community_csrf, community_post_payloads, CommunityPage, CommunityPosts, CreateCommunityPost, ToggleCommunityLike, DeleteCommunityPost, AdminCommunityPage, AdminDeleteCommunityPost
from notification_routes import router as notification_routes_router, notification_csrf_token, valid_notification_csrf, NotificationList, NotificationDetail, ReadAllNotifications, AdminNotifications, AdminSendNotification, TeacherNotifications, TeacherSendNotification
from reservation_routes import router as reservation_routes_router, RESERVATION_OPEN_MINUTES, RESERVATION_CLOSE_MINUTES, RESERVATION_MAX_MINUTES, reservation_csrf_token, valid_reservation_csrf, reservation_time_to_minutes, reservation_minutes_to_time, reservation_slot_range, reservation_slot_summary, ReservationPage, ReservationAvailableDays, ReservationAvailability, ReservationLegacyDate, AdminReservationSchedule, AdminReservationScheduleAvailability, UpdateAdminReservationSchedule, AdminReservationPage, AdminCancelReservation, ReservationDate
from auth_routes import router as auth_routes_router, Login, AdminLoginPage, AdminLogin, AdminLogout, Registration, SchoolRegistration, Logout, Reset, Session, SchoolRegistrationPost
from equipment_routes import router as equipment_routes_router, load_equipment_catalog, load_schools, find_equipment, as_form_list, resolve_equipment_selection, shortage_detail, date_range, takeout_availability, room_slot_availability, equipment_availability, equipment_admin_csrf_token, delete_equipment_upload, AdminEquipmentCatalogPage, AdminEquipmentCatalogCreate, AdminEquipmentCatalogUpdate, AdminEquipmentCatalogDelete, AdminEquipmentReservationPage, AdminCancelEquipmentReservation, AdminUpdateEquipmentReturnStatus, EquipmentReservationPage, CreateEquipmentReservation, CancelEquipmentReservation, EquipmentAvailability, EquipmentRoomAvailability, CreateEquipmentRoomReservation, CancelEquipmentRoomReservation
from mypage_routes import router as mypage_routes_router, profile_image_url, profile_csrf_token, valid_profile_csrf, delete_profile_file, process_profile_image, Mypage, SaveStudentCustomFields, UpdateProfileImage, DeleteProfileImage, CancelReservation
from teacher_routes import router as teacher_routes_router, teacher, _is_finite_number, TeacherAccountsPage, TeacherSchoolFeaturesPage, TeacherUpdateSchoolFeatures, CreateStudentCustomField, DeleteStudentCustomField
from admin_routes import router as admin_routes_router, AdminDashboard, AdminMypage, AdminAccountsPage, AdminDeleteAccount, AdminUpdateTeacherRole
from dashboard_routes import router as dashboard_routes_router, Home, Dashboard

BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = BASE_DIR / "database" / "database.db"
UPLOADS_DIR = (BASE_DIR / "uploads").resolve()
EQUIPMENT_UPLOADS_DIR = (UPLOADS_DIR / "equipment").resolve()
STUDY_UPLOAD_MAX_BYTES = 100 * 1024 * 1024
PROFILE_UPLOADS_DIR = (UPLOADS_DIR / "profile").resolve()
STUDY_IMAGE_UPLOADS_DIR = (UPLOADS_DIR / "study-images").resolve()
MENTOR_PROFILE_UPLOADS_DIR = (UPLOADS_DIR / "mentor-profile").resolve()
TEKNE_CHAT_STORAGE_DIR = (UPLOADS_DIR / "tekne-chat").resolve()
PROFILE_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
EQUIPMENT_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
STUDY_IMAGE_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
MENTOR_PROFILE_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
PROFILE_MAX_BYTES = 5 * 1024 * 1024
PROFILE_MAX_PIXELS = 25_000_000
PROFILE_IMAGE_SIZE = (512, 512)
PROFILE_ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
PROFILE_ALLOWED_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
PROFILE_ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}
JST = datetime.timezone(datetime.timedelta(hours=9))



app = FastAPI()

conn = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
cursor = conn.cursor()
initialize_database(conn, cursor, DATABASE_PATH)
with closing(connect_studies(DATABASE_PATH)) as study_db:
    initialize_studies(study_db)

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
app.mount("/uploads/profile", StaticFiles(directory=str(PROFILE_UPLOADS_DIR)), name="profile_uploads")
app.mount("/uploads/equipment", StaticFiles(directory=str(EQUIPMENT_UPLOADS_DIR)), name="equipment_uploads")
app.mount("/uploads/mentor-profile", StaticFiles(directory=str(MENTOR_PROFILE_UPLOADS_DIR)), name="mentor_profile_uploads")

def admin_template_context(request):
    context = {"is_super_admin": getattr(request.state, "admin_role", None) == "super_admin"}
    admin_id = request.session.get("admin_id")
    if getattr(request.state, "admin_role", None) and admin_id and request.url.path.startswith("/admin"):
        with closing(sqlite3.connect(DATABASE_PATH)) as db:
            context["mentor_inquiry_unread_count"] = admin_unread_inquiry_count(db, admin_id)
    return context


def student_template_context(request):
    user_id = request.session.get("user_id")
    unread_count = 0
    if request.session.get("user_login") is True and user_id:
        with closing(sqlite3.connect(DATABASE_PATH)) as db:
            unread_count = db.execute(
                "SELECT COUNT(*) FROM notification WHERE recipient_user_id = ? AND is_read = 0",
                (user_id,)
            ).fetchone()[0]
    features = {key: True for key, _ in STUDENT_FEATURES}
    if request.session.get("user_login") is True and user_id:
        with closing(sqlite3.connect(DATABASE_PATH)) as db:
            student = db.execute("SELECT school FROM student WHERE id=?", (user_id,)).fetchone()
            if student:
                features = school_feature_flags(db, student[0])
    return {"unread_notification_count": unread_count, "student_features": features}


templates = Jinja2Templates(directory=str(BASE_DIR / "templates"), context_processors=[student_template_context, admin_template_context])
templates.env.filters["notification_category"] = notification_category
templates.env.filters["notification_category_label"] = notification_category_label
templates.env.filters["linkify"] = linkify
templates.env.filters["announcement_period"] = format_period
app.include_router(build_announcement_router(DATABASE_PATH, templates))
app.include_router(build_admin_router(DATABASE_PATH, templates, MENTOR_PROFILE_UPLOADS_DIR))
app.include_router(build_school_feature_router(DATABASE_PATH, templates))
app.include_router(build_password_router(DATABASE_PATH))
app.include_router(create_template_router(lambda: DATABASE_PATH, templates))
app.include_router(build_mentor_router(DATABASE_PATH, templates, MENTOR_PROFILE_UPLOADS_DIR))
app.include_router(build_mentor_inquiry_router(DATABASE_PATH, templates))
tekne_chat_router, tekne_chat_service = build_tekne_chat_router(DATABASE_PATH, templates, TEKNE_CHAT_STORAGE_DIR)
app.include_router(tekne_chat_router)
app.include_router(build_group_report_router(DATABASE_PATH, templates, tekne_chat_service, STUDY_IMAGE_UPLOADS_DIR))
app.include_router(build_report_review_router(DATABASE_PATH, templates, tekne_chat_service, STUDY_IMAGE_UPLOADS_DIR, UPLOADS_DIR))
app.include_router(build_report_archive_router(DATABASE_PATH, templates, STUDY_IMAGE_UPLOADS_DIR, require_super_admin))
app.include_router(build_workspace_frame_router(DATABASE_PATH, templates))


async def _tekne_chat_cleanup_loop():
    while True:
        try:
            await asyncio.to_thread(cleanup_expired_groups, DATABASE_PATH, TEKNE_CHAT_STORAGE_DIR)
        except Exception:
            logging.exception("Daily TEKNE chat cleanup failed")
        await asyncio.sleep(datetime.timedelta(days=1).total_seconds())


GROUP_REPORT_SNAPSHOT_INTERVAL_SECONDS = 5 * 60


async def _group_report_snapshot_loop():
    # 先生が指定した日の終わりに成果レポートの下書きを永久保存する。停止中に過ぎた日は起動時に保存する。
    while True:
        try:
            await asyncio.to_thread(run_scheduled_snapshots, DATABASE_PATH)
        except Exception:
            logging.exception("Scheduled group report snapshot failed")
        # 提出期限を過ぎた提出のまとめ（自動提出）と、期限前のリマインド通知
        for job, label in ((run_report_deadlines, "deadline"), (run_report_reminders, "reminder")):
            try:
                await asyncio.to_thread(job, DATABASE_PATH)
            except Exception:
                logging.exception("Group report %s job failed", label)
        await asyncio.sleep(GROUP_REPORT_SNAPSHOT_INTERVAL_SECONDS)


@app.on_event("startup")
async def start_tekne_chat_cleanup():
    app.state.tekne_chat_cleanup_task = asyncio.create_task(_tekne_chat_cleanup_loop())
    app.state.group_report_snapshot_task = asyncio.create_task(_group_report_snapshot_loop())


@app.on_event("shutdown")
async def stop_tekne_chat_cleanup():
    for name in ("tekne_chat_cleanup_task", "group_report_snapshot_task"):
        task = getattr(app.state, name, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass









with closing(sqlite3.connect(DATABASE_PATH, timeout=10)) as community_cleanup_db:
    community_cleanup_db.execute("BEGIN IMMEDIATE")
    cleanup_deleted_community_posts(community_cleanup_db)
    community_cleanup_db.commit()






































#classの定義
#httpが呼び出されたとき最初に実行
class LoginCheckMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        #loginしてから一日以上たったらログアウト
        if request.session.get("teacher_login") == True:
            login_time = datetime.datetime.strptime(
                request.session.get("teacher_time"),
                "%Y-%m-%d %H:%M:%S"
            )
            if (datetime.datetime.now() - login_time).days >= 1:
                request.session.pop("teacher_login", None)
                request.session.pop("teacher_id", None)
                request.session.pop("teacher_time", None)
                print("teacherログアウト")
        
        if request.session.get("user_login") == True:
            login_time = datetime.datetime.strptime(
                request.session.get("user_time"),
                "%Y-%m-%d %H:%M:%S"
            )
            if (datetime.datetime.now() - login_time).days >= 1:
                try:
                    chat_token = request.session.get("tekne_chat_session")
                    revoke_chat_session(DATABASE_PATH, chat_token)
                    await tekne_chat_service.connections.close_session(chat_token)
                except sqlite3.Error:
                    logging.exception("Failed to revoke expired TEKNE chat session")
                request.session.pop("user_login", None)
                request.session.pop("user_id", None)
                request.session.pop("user_time", None)
                request.session.pop("tekne_chat_session", None)
                print("userログアウト")

        if request.session.get("admin_login") == True:
            login_time = datetime.datetime.strptime(
                request.session.get("admin_time"),
                "%Y-%m-%d %H:%M:%S"
            )
            if (datetime.datetime.now() - login_time).days >= 1:
                request.session.pop("admin_login", None)
                request.session.pop("admin_id", None)
                request.session.pop("admin_time", None)
                print("adminログアウト")

        # Reload authority from SQLite on every request, including the login page.
        request.state.admin_role = None
        if request.session.get("admin_login") is True:
            with closing(sqlite3.connect(DATABASE_PATH)) as db:
                admin = active_admin(db, request)
                must_change_password = False
                if admin is not None:
                    must_change_password = bool(db.execute(
                        "SELECT must_change_password FROM admin WHERE id=?", (admin[0],)
                    ).fetchone()[0])
            if admin is None:
                for key in ("admin_login", "admin_id", "admin_time"):
                    request.session.pop(key, None)
            else:
                request.state.admin_role = admin[2]
                request.state.admin_must_change_password = must_change_password

        #ログインが必要なページにアクセスした場合、ログインページにリダイレクト
        #ログインなしでもアクセスできるページを定義
        public_paths = [
            "/login",
            "/registration",
            "/school-registration",
            "/session",
            "/logout",
            "/admin/login"
        ]

        # 静的ファイルなどはそのまま通す
        if (
            request.url.path.startswith("/static") or
            request.url.path.startswith("/uploads")
        ):
            return await call_next(request)

        # public_paths は誰でもアクセス可能
        if request.url.path in public_paths:
            return await call_next(request)

        # admin 配下は admin 用セッションだけを許可する
        if request.url.path.startswith("/admin"):
            if request.session.get("admin_login") == True:
                if getattr(request.state, "admin_must_change_password", False) and request.url.path not in {
                    "/admin/first-password", "/admin/logout"
                }:
                    return RedirectResponse("/admin/first-password", status_code=303)
                if not getattr(request.state, "admin_must_change_password", False) and request.url.path == "/admin/first-password":
                    return RedirectResponse("/admin", status_code=303)
                return await call_next(request)
            return RedirectResponse("/admin/login", status_code=303)

        # Student and teacher identities may coexist in one session. Authorize
        # teacher routes with teacher credentials and all other student routes
        # with student credentials.
        if request.url.path.startswith("/teacher"):
            if request.session.get("teacher_login") is True:
                return await call_next(request)
            return RedirectResponse("/login", status_code=303)

        if request.session.get("user_login") is True:
            feature = feature_for_student_path(request.url.path)
            if feature and not enabled_for_student(DATABASE_PATH, request.session.get("user_id"), feature):
                return JSONResponse({"detail": "この機能は現在利用できません。"}, status_code=404)
            return await call_next(request)

        if request.session.get("teacher_login") is True:
            return RedirectResponse("/teacher", status_code=303)
        # 未ログインはログインページへ
        return RedirectResponse("/login", status_code=303)

app.add_middleware(LoginCheckMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret(DATABASE_PATH)
)















#get関数






































































































#teacherページ



















#仮 sessionの中を確認


#post関数


# 分割したルーターを登録する（元の main.py と同じ URL・メソッド）
app.include_router(community_router)
app.include_router(notification_routes_router)
app.include_router(reservation_routes_router)
app.include_router(auth_routes_router)
app.include_router(equipment_routes_router)
app.include_router(mypage_routes_router)
app.include_router(teacher_routes_router)
app.include_router(admin_routes_router)
app.include_router(dashboard_routes_router)
