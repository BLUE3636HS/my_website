"""設備の持ち出し・部屋予約と、管理者の設備カタログ・設備予約管理。"""
from contextlib import closing
from csrf import issue_csrf_token
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from notifications import create_notification
from notifications import equipment_bulk_body
from notifications import reservation_body
from pathlib import Path
from starlette.datastructures import UploadFile as StarletteUploadFile
from uuid import uuid4
import datetime
import logging
import secrets
import sqlite3
from app_context import ctx
from mypage_routes import process_profile_image
from fastapi import APIRouter

router = APIRouter()


def load_equipment_catalog():
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT id,name,image,content,count,usage_type FROM equipment_catalog ORDER BY id"
        ).fetchall()]


def load_schools():
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        rows = db.execute("""SELECT name FROM registered_school WHERE TRIM(name) <> ''
            UNION SELECT school FROM student WHERE TRIM(school) <> ''
            UNION SELECT school FROM teacher WHERE TRIM(school) <> ''
            ORDER BY name""").fetchall()
    return [row[0].strip() for row in rows if row[0] and row[0].strip()]


def find_equipment(catalog, equipment_id=None, equipment_name=None):
    if equipment_id:
        return next((item for item in catalog if item["id"] == equipment_id), None)
    if equipment_name:
        return next((item for item in catalog if item["name"] == equipment_name), None)
    return None


def as_form_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def resolve_equipment_selection(catalog, equipment_ids, quantities, usage_type):
    """Validate a multi-item request and return [(item, quantity), ...].

    All items must belong to the same usage type (takeout or in_room) as the endpoint.
    """
    ids = [str(value).strip() for value in as_form_list(equipment_ids)]
    quantities = as_form_list(quantities)
    if not ids or any(not value for value in ids):
        raise HTTPException(status_code=400, detail="器具を選択してください。")
    if len(quantities) != len(ids):
        raise HTTPException(status_code=400, detail="器具ごとに数量を選択してください。")
    if len(set(ids)) != len(ids):
        raise HTTPException(status_code=400, detail="同じ器具が重複して選択されています。")
    items = [find_equipment(catalog, equipment_id=value) for value in ids]
    if any(item is None for item in items):
        raise HTTPException(status_code=400, detail="選択した器具は利用できません。")
    # 工作室内ではすべての器具を使える。持ち出しは「持ち出し可能」の器具だけ。
    if usage_type == "takeout":
        room_only = [item["name"] for item in items if item["usage_type"] != "takeout"]
        if room_only:
            raise HTTPException(
                status_code=400,
                detail=f"工作室内のみの器具は持ち出し予約できません: {'、'.join(room_only)}"
            )
    if any(quantity < 1 for quantity in quantities):
        raise HTTPException(status_code=400, detail="数量と使用目的を入力してください。")
    return list(zip(items, quantities))


def shortage_detail(prefix, shortages):
    lines = "、".join(f"{name}（利用可能数: {available}）" for name, available in shortages)
    return f"{prefix}{lines}"


def date_range(start_day, end_day):
    current = start_day
    while current <= end_day:
        yield current
        current += datetime.timedelta(days=1)


def takeout_availability(item, start_day, end_day, db=None):
    database = db or ctx.conn
    rows = database.execute(
        """
        SELECT start_day, end_day, quantity
        FROM equipment_reservation
        WHERE (equipment_id = ? OR ((equipment_id IS NULL OR equipment_id = '') AND equipment = ?))
          AND start_day <= ? AND end_day >= ?
        """,
        (item["id"], item["name"], end_day.isoformat(), start_day.isoformat())
    ).fetchall()
    reserved_by_day = {day.isoformat(): 0 for day in date_range(start_day, end_day)}
    for reserved_start, reserved_end, quantity in rows:
        overlap_start = max(start_day, datetime.date.fromisoformat(reserved_start))
        overlap_end = min(end_day, datetime.date.fromisoformat(reserved_end))
        for day in date_range(overlap_start, overlap_end):
            reserved_by_day[day.isoformat()] += quantity
    # 持ち出し可能な器具は工作室内でも予約できるため、室内利用の分も在庫から差し引く。
    # 持ち出しは日単位なので、その日の室内利用の同時使用数のピークを丸一日分として扱う。
    room_rows = database.execute(
        """
        SELECT use_day, start_time, end_time, quantity
        FROM equipment_room_reservation
        WHERE equipment_id = ? AND use_day >= ? AND use_day <= ?
        """,
        (item["id"], start_day.isoformat(), end_day.isoformat())
    ).fetchall()
    room_by_day = {}
    for use_day, room_start, room_end, quantity in room_rows:
        room_by_day.setdefault(use_day, []).append((room_start, room_end, quantity))
    for use_day, bookings in room_by_day.items():
        if use_day in reserved_by_day:
            # 同時使用数のピークは、いずれかの予約の開始時刻で発生する
            reserved_by_day[use_day] += max(
                sum(q for s, e, q in bookings if s <= moment < e)
                for moment, _, _ in bookings
            )
    peak_reserved = max(reserved_by_day.values(), default=0)
    return {
        **item,
        "reserved": peak_reserved,
        "available": max(item["count"] - peak_reserved, 0),
        "reserved_by_day": reserved_by_day
    }


def room_slot_availability(item, use_day, db=None):
    database = db or ctx.conn
    rows = database.execute(
        """
        SELECT start_time, end_time, quantity
        FROM equipment_room_reservation
        WHERE equipment_id = ? AND use_day = ?
        """,
        (item["id"], use_day.isoformat())
    ).fetchall()
    # 持ち出し中の数は、その日の全時間帯で室内利用にも使えない
    takeout_reserved = database.execute(
        """
        SELECT COALESCE(SUM(quantity), 0)
        FROM equipment_reservation
        WHERE (equipment_id = ? OR ((equipment_id IS NULL OR equipment_id = '') AND equipment = ?))
          AND start_day <= ? AND end_day >= ?
        """,
        (item["id"], item["name"], use_day.isoformat(), use_day.isoformat())
    ).fetchone()[0]
    now = datetime.datetime.now(ctx.JST)
    slots = []
    for total_minutes in range(9 * 60, 20 * 60 + 1, 30):
        start_time = f"{total_minutes // 60:02d}:{total_minutes % 60:02d}"
        end_minutes = total_minutes + 30
        end_time = f"{end_minutes // 60:02d}:{end_minutes % 60:02d}"
        reserved = takeout_reserved + sum(
            quantity for reserved_start, reserved_end, quantity in rows
            if reserved_start < end_time and reserved_end > start_time
        )
        slot_start = datetime.datetime.combine(
            use_day,
            datetime.time(total_minutes // 60, total_minutes % 60),
            tzinfo=ctx.JST
        )
        closed = use_day == now.date() and slot_start < now
        slots.append({
            "start_time": start_time,
            "end_time": end_time,
            "reserved_quantity": reserved,
            "available_quantity": max(item["count"] - reserved, 0),
            "closed": closed
        })
    return slots


def equipment_availability(equipment, start_day, end_day, catalog):
    """Compatibility wrapper for the original name-based takeout lookup."""
    item = find_equipment(catalog, equipment_name=equipment)
    if item is None:
        return None
    return takeout_availability(
        item,
        datetime.date.fromisoformat(start_day),
        datetime.date.fromisoformat(end_day)
    )


def equipment_admin_csrf_token(request):
    return issue_csrf_token(request, "equipment_catalog_csrf_token")


def delete_equipment_upload(image_url):
    prefix = "/uploads/equipment/"
    if not image_url or not image_url.startswith(prefix):
        return
    filename = image_url[len(prefix):]
    if Path(filename).name != filename:
        return
    target = (ctx.EQUIPMENT_UPLOADS_DIR / filename).resolve()
    if target.parent == ctx.EQUIPMENT_UPLOADS_DIR:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            logging.exception("Failed to remove unused equipment image")


@router.get("/admin/equipment-catalog", response_class=HTMLResponse)
async def AdminEquipmentCatalogPage(request: Request):
    if request.session.get("admin_login") is not True:
        return RedirectResponse("/admin/login", status_code=303)
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        items = [dict(row) for row in db.execute(
            "SELECT id,name,image,content,count,usage_type FROM equipment_catalog ORDER BY name,id"
        ).fetchall()]
    notice = request.session.pop("equipment_catalog_notice", None)
    return ctx.templates.TemplateResponse(
        request=request,
        name="admin/equipment_catalog.html",
        context={"request": request, "admin_id": request.session.get("admin_id"),
                 "items": items, "csrf_token": equipment_admin_csrf_token(request), "notice": notice}
    )


@router.post("/admin/equipment-catalog")
async def AdminEquipmentCatalogCreate(request: Request):
    if request.session.get("admin_login") is not True:
        return RedirectResponse("/admin/login", status_code=303)
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    expected = request.session.get("equipment_catalog_csrf_token", "")
    if not expected or not csrf_token or not secrets.compare_digest(expected, csrf_token):
        raise HTTPException(status_code=403, detail="CSRFトークンが不正です。画面を再読み込みしてください。")

    name = str(form.get("name") or "").strip()
    content = str(form.get("content") or "").strip()
    usage_type = str(form.get("usage_type") or "").strip()
    try:
        count = int(str(form.get("count") or ""))
    except ValueError:
        count = 0
    upload = form.get("image")
    error = None
    if not name or len(name) > 100:
        error = "器具名を1～100文字で入力してください。"
    elif len(content) > 500:
        error = "説明は500文字以内で入力してください。"
    elif count < 1 or count > 100000:
        error = "数量は1～100000の整数で入力してください。"
    elif usage_type not in {"takeout", "in_room"}:
        error = "利用区分を選択してください。"
    elif not isinstance(upload, StarletteUploadFile) or not upload.filename:
        error = "器具画像を選択してください。"

    processed = None
    if error is None:
        suffix = Path(upload.filename or "").suffix.lower()
        content_type = (upload.content_type or "").lower()
        if suffix not in ctx.PROFILE_ALLOWED_SUFFIXES or content_type not in ctx.PROFILE_ALLOWED_CONTENT_TYPES:
            error = "JPEG、PNG、WebP形式の画像を選択してください。"
        else:
            contents = await upload.read(ctx.PROFILE_MAX_BYTES + 1)
            await upload.close()
            if len(contents) > ctx.PROFILE_MAX_BYTES:
                error = "画像ファイルは5MB以下にしてください。"
            else:
                processed, error = process_profile_image(contents)
    if error:
        request.session["equipment_catalog_notice"] = {"type": "error", "message": error}
        return RedirectResponse("/admin/equipment-catalog", status_code=303)

    equipment_id = "EQ" + uuid4().hex.upper()
    filename = f"{uuid4().hex}.webp"
    final_path = ctx.EQUIPMENT_UPLOADS_DIR / filename
    temporary_path = ctx.EQUIPMENT_UPLOADS_DIR / f".{filename}.tmp"
    try:
        temporary_path.write_bytes(processed)
        temporary_path.replace(final_path)
        with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db, db:
            db.execute("""INSERT INTO equipment_catalog(id,name,image,content,count,usage_type)
                VALUES(?,?,?,?,?,?)""",
                (equipment_id, name, f"/uploads/equipment/{filename}", content, count, usage_type))
    except (OSError, sqlite3.Error):
        temporary_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        request.session["equipment_catalog_notice"] = {
            "type": "error", "message": "器具を保存できませんでした。時間をおいて再度お試しください。"
        }
        return RedirectResponse("/admin/equipment-catalog", status_code=303)
    request.session["equipment_catalog_notice"] = {"type": "success", "message": "器具を登録しました。"}
    request.session["equipment_catalog_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/admin/equipment-catalog", status_code=303)


@router.post("/admin/equipment-catalog/{equipment_id}")
async def AdminEquipmentCatalogUpdate(request: Request, equipment_id: str):
    if request.session.get("admin_login") is not True:
        return RedirectResponse("/admin/login", status_code=303)
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    expected = request.session.get("equipment_catalog_csrf_token", "")
    if not expected or not csrf_token or not secrets.compare_digest(expected, csrf_token):
        raise HTTPException(status_code=403, detail="CSRFトークンが不正です。画面を再読み込みしてください。")

    name = str(form.get("name") or "").strip()
    content = str(form.get("content") or "").strip()
    usage_type = str(form.get("usage_type") or "").strip()
    try:
        count = int(str(form.get("count") or ""))
    except ValueError:
        count = 0
    upload = form.get("image")
    has_upload = isinstance(upload, StarletteUploadFile) and bool(upload.filename)
    error = None
    if not name or len(name) > 100:
        error = "器具名を1～100文字で入力してください。"
    elif len(content) > 500:
        error = "説明は500文字以内で入力してください。"
    elif count < 1 or count > 100000:
        error = "数量は1～100000の整数で入力してください。"
    elif usage_type not in {"takeout", "in_room"}:
        error = "利用区分を選択してください。"
    elif upload is not None and upload != "" and not isinstance(upload, StarletteUploadFile):
        error = "画像ファイルを正しく選択してください。"

    processed = None
    if error is None and has_upload:
        suffix = Path(upload.filename or "").suffix.lower()
        content_type = (upload.content_type or "").lower()
        if suffix not in ctx.PROFILE_ALLOWED_SUFFIXES or content_type not in ctx.PROFILE_ALLOWED_CONTENT_TYPES:
            error = "JPEG、PNG、WebP形式の画像を選択してください。"
        else:
            contents = await upload.read(ctx.PROFILE_MAX_BYTES + 1)
            await upload.close()
            if len(contents) > ctx.PROFILE_MAX_BYTES:
                error = "画像ファイルは5MB以下にしてください。"
            else:
                processed, error = process_profile_image(contents)
    if error:
        request.session["equipment_catalog_notice"] = {"type": "error", "message": error}
        return RedirectResponse("/admin/equipment-catalog", status_code=303)

    filename = f"{uuid4().hex}.webp" if has_upload else None
    final_path = ctx.EQUIPMENT_UPLOADS_DIR / filename if filename else None
    temporary_path = ctx.EQUIPMENT_UPLOADS_DIR / f".{filename}.tmp" if filename else None
    try:
        if filename:
            temporary_path.write_bytes(processed)
            temporary_path.replace(final_path)
        with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT image FROM equipment_catalog WHERE id=?", (equipment_id,)).fetchone()
            if existing is None:
                db.rollback()
                raise LookupError("equipment not found")
            image_url = f"/uploads/equipment/{filename}" if filename else existing[0]
            db.execute("""UPDATE equipment_catalog
                SET name=?,content=?,count=?,usage_type=?,image=? WHERE id=?""",
                (name, content, count, usage_type, image_url, equipment_id))
            db.commit()
        if filename:
            delete_equipment_upload(existing[0])
    except LookupError:
        if temporary_path:
            temporary_path.unlink(missing_ok=True)
        if final_path:
            final_path.unlink(missing_ok=True)
        request.session["equipment_catalog_notice"] = {"type": "error", "message": "器具が見つかりません。"}
        return RedirectResponse("/admin/equipment-catalog", status_code=303)
    except (OSError, sqlite3.Error):
        if temporary_path:
            temporary_path.unlink(missing_ok=True)
        if final_path:
            final_path.unlink(missing_ok=True)
        request.session["equipment_catalog_notice"] = {
            "type": "error", "message": "器具を更新できませんでした。時間をおいて再度お試しください。"
        }
        return RedirectResponse("/admin/equipment-catalog", status_code=303)
    request.session["equipment_catalog_notice"] = {"type": "success", "message": "器具情報を更新しました。"}
    request.session["equipment_catalog_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/admin/equipment-catalog", status_code=303)


@router.post("/admin/equipment-catalog/{equipment_id}/delete")
async def AdminEquipmentCatalogDelete(request: Request, equipment_id: str, csrf_token: str = Form(...)):
    if request.session.get("admin_login") is not True:
        return RedirectResponse("/admin/login", status_code=303)
    expected = request.session.get("equipment_catalog_csrf_token", "")
    if not expected or not secrets.compare_digest(expected, csrf_token):
        raise HTTPException(status_code=403, detail="CSRFトークンが不正です。画面を再読み込みしてください。")
    message = "器具が見つかりません。"
    notice_type = "error"
    try:
        with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("SELECT name,image FROM equipment_catalog WHERE id=?", (equipment_id,)).fetchone()
            if item:
                takeout_history = db.execute("""SELECT 1 FROM equipment_reservation
                    WHERE equipment_id=? OR ((equipment_id IS NULL OR equipment_id='') AND equipment=?) LIMIT 1""",
                    (equipment_id, item[0])).fetchone()
                room_history = db.execute(
                    "SELECT 1 FROM equipment_room_reservation WHERE equipment_id=? LIMIT 1", (equipment_id,)
                ).fetchone()
                if takeout_history or room_history:
                    message = "予約記録がある器具は削除できません。"
                else:
                    db.execute("DELETE FROM equipment_catalog WHERE id=?", (equipment_id,))
                    db.commit()
                    delete_equipment_upload(item[1])
                    message = "器具を削除しました。"
                    notice_type = "success"
                if db.in_transaction:
                    db.rollback()
            else:
                db.rollback()
    except sqlite3.Error:
        message = "器具を削除できませんでした。時間をおいて再度お試しください。"
    request.session["equipment_catalog_notice"] = {"type": notice_type, "message": message}
    request.session["equipment_catalog_csrf_token"] = secrets.token_urlsafe(32)
    return RedirectResponse("/admin/equipment-catalog", status_code=303)


@router.get("/admin/equipment-reservation", response_class=HTMLResponse)
async def AdminEquipmentReservationPage(
    request: Request,
    start_day: str = None,
    end_day: str = None,
    unreturned_only: str = None
):
    if request.session.get("admin_login") != True:
        return RedirectResponse("/admin/login", status_code=303)

    today = datetime.datetime.now(ctx.JST).date().isoformat()
    show_unreturned_only = unreturned_only == "1"

    takeout_conditions = []
    takeout_params = []
    if start_day and end_day:
        takeout_conditions.append("start_day <= ? AND end_day >= ?")
        takeout_params.extend((end_day, start_day))
    if show_unreturned_only:
        takeout_conditions.append("returned = 0")
    takeout_where = (
        f"WHERE {' AND '.join(takeout_conditions)}" if takeout_conditions else ""
    )
    ctx.cursor.execute(f"""
        SELECT id, userid, equipment, start_day, end_day, quantity, purpose, note, returned,
               CASE WHEN end_day < ? AND returned = 0 THEN 1 ELSE 0 END AS is_overdue
        FROM equipment_reservation
        {takeout_where}
        ORDER BY start_day ASC, id ASC
    """, [today, *takeout_params])
    equipment_reservations = ctx.cursor.fetchall()

    room_conditions = []
    room_params = []
    if start_day and end_day:
        room_conditions.append("use_day >= ? AND use_day <= ?")
        room_params.extend((start_day, end_day))
    room_where = f"WHERE {' AND '.join(room_conditions)}" if room_conditions else ""
    ctx.cursor.execute(f"""
        SELECT id, userid, equipment, use_day, start_time, end_time, quantity, purpose, note
        FROM equipment_room_reservation
        {room_where}
        ORDER BY use_day ASC, start_time ASC, id ASC
    """, room_params)
    equipment_room_reservations = ctx.cursor.fetchall()

    csrf_token = request.session.get("equipment_reservation_csrf_token")
    if not csrf_token:
        csrf_token = secrets.token_urlsafe(32)
        request.session["equipment_reservation_csrf_token"] = csrf_token
    notice = request.session.pop("equipment_reservation_notice", None)

    return ctx.templates.TemplateResponse(
        request=request,
        name="admin/equipment_reservation.html",
        context={
            "request": request,
            "admin_id": request.session.get("admin_id"),
            "equipment_reservations": equipment_reservations,
            "equipment_room_reservations": equipment_room_reservations,
            "start_day": start_day,
            "end_day": end_day,
            "unreturned_only": show_unreturned_only,
            "csrf_token": csrf_token,
            "notice": notice
        }
    )


@router.post("/admin/equipment-reservation/cancel")
async def AdminCancelEquipmentReservation(
    request: Request,
    reservation_type: str = Form(...),
    reservation_id: int = Form(...),
    csrf_token: str = Form(...)
):
    if request.session.get("admin_login") != True:
        return RedirectResponse("/admin/login", status_code=303)

    session_token = request.session.get("equipment_reservation_csrf_token", "")
    if not session_token or not secrets.compare_digest(csrf_token, session_token):
        request.session["equipment_reservation_notice"] = {
            "type": "error",
            "message": "操作を確認できませんでした。ページを再読み込みして、もう一度お試しください。"
        }
        return RedirectResponse("/admin/equipment-reservation", status_code=303)

    table_by_type = {
        "takeout": "equipment_reservation",
        "in_room": "equipment_room_reservation"
    }
    table = table_by_type.get(reservation_type)
    if table is None:
        request.session["equipment_reservation_notice"] = {
            "type": "error",
            "message": "予約種別が正しくありません。"
        }
        return RedirectResponse("/admin/equipment-reservation", status_code=303)

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        reservation = db.execute(f"SELECT * FROM {table} WHERE id = ?", (reservation_id,)).fetchone()
        deleted_count = db.execute(f"DELETE FROM {table} WHERE id = ?", (reservation_id,)).rowcount
        if deleted_count == 1 and reservation is not None:
            related_type = "equipment_takeout" if reservation_type == "takeout" else "equipment_in_room"
            create_notification(
                db, reservation["userid"], "実験器具の予約がキャンセルされました",
                reservation_body(related_type, reservation), "reservation_cancelled",
                related_type, reservation_id
            )
        db.commit()

    if deleted_count != 1:
        request.session["equipment_reservation_notice"] = {
            "type": "error",
            "message": "取消対象の予約が見つかりませんでした。"
        }
    else:
        request.session["equipment_reservation_notice"] = {
            "type": "success",
            "message": "実験器具の予約を取り消しました。"
        }
        request.session["equipment_reservation_csrf_token"] = secrets.token_urlsafe(32)

    return RedirectResponse("/admin/equipment-reservation", status_code=303)


@router.post("/admin/equipment-reservation/return-status")
async def AdminUpdateEquipmentReturnStatus(
    request: Request,
    reservation_type: str = Form(...),
    reservation_id: int = Form(...),
    returned: int = Form(...),
    csrf_token: str = Form(...)
):
    if request.session.get("admin_login") != True:
        return RedirectResponse("/admin/login", status_code=303)

    session_token = request.session.get("equipment_reservation_csrf_token", "")
    if not session_token or not secrets.compare_digest(csrf_token, session_token):
        request.session["equipment_reservation_notice"] = {
            "type": "error",
            "message": "操作を確認できませんでした。ページを再読み込みして、もう一度お試しください。"
        }
        return RedirectResponse("/admin/equipment-reservation", status_code=303)

    if reservation_type != "takeout" or returned not in (0, 1):
        request.session["equipment_reservation_notice"] = {
            "type": "error",
            "message": "返却状態の指定が正しくありません。"
        }
        return RedirectResponse("/admin/equipment-reservation", status_code=303)

    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        updated_count = db.execute(
            "UPDATE equipment_reservation SET returned = ? WHERE id = ?",
            (returned, reservation_id)
        ).rowcount
        db.commit()

    if updated_count != 1:
        request.session["equipment_reservation_notice"] = {
            "type": "error",
            "message": "更新対象の予約が見つかりませんでした。"
        }
    else:
        request.session["equipment_reservation_notice"] = {
            "type": "success",
            "message": "返却状態を更新しました。"
        }
        request.session["equipment_reservation_csrf_token"] = secrets.token_urlsafe(32)

    return RedirectResponse("/admin/equipment-reservation", status_code=303)


@router.get("/equipment-reservation", response_class=HTMLResponse)
async def EquipmentReservationPage(request: Request):
    today = datetime.date.today().isoformat()
    # 更新したJS/CSSが古いキャッシュのまま使われないよう、更新日時をクエリに付ける
    asset_version = max(
        int((ctx.BASE_DIR / "static" / path).stat().st_mtime)
        for path in ("equipment_reservation.js", "student/equipment_reservation.css")
    )
    return ctx.templates.TemplateResponse(
        request=request,
        name="equipment_reservation.html",
        context={
            "request": request,
            "asset_version": asset_version,
            "catalog": load_equipment_catalog(),
            "selected_day": today,
            "user_login": request.session.get("user_login"),
            "user_id": request.session.get("user_id")
        }
    )


@router.post("/equipment-reservation")
async def CreateEquipmentReservation(
    request: Request,
    equipment_id: list[str] = Form([]),
    equipment: str = Form(""),
    start_day: str = Form(...),
    end_day: str = Form(...),
    quantity: list[int] = Form(...),
    purpose: str = Form(...),
    note: str = Form("")
):
    catalog = load_equipment_catalog()
    equipment_ids = [value for value in as_form_list(equipment_id) if str(value).strip()]
    if not equipment_ids and equipment:
        # Legacy name-based single reservation.
        legacy_item = find_equipment(catalog, equipment_name=equipment)
        if legacy_item is None:
            raise HTTPException(status_code=400, detail="選択した器具は利用できません。")
        equipment_ids = [legacy_item["id"]]
    selection = resolve_equipment_selection(catalog, equipment_ids, quantity, "takeout")
    try:
        start = datetime.date.fromisoformat(start_day)
        end = datetime.date.fromisoformat(end_day)
    except ValueError:
        raise HTTPException(status_code=400, detail="日付の形式が正しくありません。")
    if start < datetime.datetime.now(ctx.JST).date() or end < start:
        raise HTTPException(status_code=400, detail="利用日を正しく指定してください。")
    if (end - start).days + 1 > 7:
        raise HTTPException(status_code=400, detail="貸出期間は最長7日間です。")
    clean_purpose = purpose.strip()
    clean_note = note.strip()
    if not clean_purpose:
        raise HTTPException(status_code=400, detail="数量と使用目的を入力してください。")
    if len(clean_purpose) > 500 or len(clean_note) > 500:
        raise HTTPException(status_code=400, detail="使用目的と備考は500文字以内で入力してください。")

    user_id = request.session.get("user_id")
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            shortages = []
            for item, item_quantity in selection:
                available = takeout_availability(item, start, end, db)["available"]
                if item_quantity > available:
                    shortages.append((item["name"], available))
            if shortages:
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=shortage_detail("選択した期間は必要な数量を確保できません。", shortages)
                )
            reservation_ids = []
            rows = []
            for item, item_quantity in selection:
                reservation_ids.append(db.execute("""INSERT INTO equipment_reservation
                    (userid, equipment, start_day, end_day, quantity, purpose, note, equipment_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (
                        user_id, item["name"], start.isoformat(),
                        end.isoformat(), item_quantity, clean_purpose, clean_note, item["id"]
                    )).lastrowid)
                rows.append({
                    "equipment": item["name"], "start_day": start.isoformat(),
                    "end_day": end.isoformat(), "quantity": item_quantity
                })
            create_notification(
                db, user_id, "実験器具の予約を受け付けました",
                equipment_bulk_body("equipment_takeout", rows),
                "reservation_created", "equipment_takeout", reservation_ids[0]
            )
            db.commit()
        except HTTPException:
            raise
        except Exception:
            db.rollback()
            raise
    return {"result": True, "reservation_ids": reservation_ids}


@router.get("/mypage/equipment-reservation/{reservation_id}/cancel")
async def CancelEquipmentReservation(request: Request, reservation_id: int):
    user_id = request.session.get("user_id")
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        reservation = db.execute("SELECT * FROM equipment_reservation WHERE id = ? AND userid = ?", (reservation_id, user_id)).fetchone()
        if reservation is not None:
            deleted = db.execute("DELETE FROM equipment_reservation WHERE id = ? AND userid = ?", (reservation_id, user_id)).rowcount
            if deleted == 1:
                create_notification(
                    db, user_id, "実験器具の予約がキャンセルされました",
                    reservation_body("equipment_takeout", reservation), "reservation_cancelled",
                    "equipment_takeout", reservation_id
                )
        db.commit()
    return RedirectResponse("/mypage", status_code=303)


@router.get("/equipment-availability")
async def EquipmentAvailability(start_day: str, end_day: str, equipment_id: str = "", equipment: str = ""):
    item = find_equipment(load_equipment_catalog(), equipment_id=equipment_id, equipment_name=equipment)
    if item is None:
        raise HTTPException(status_code=404, detail="器具が見つかりません。")
    if item["usage_type"] != "takeout":
        raise HTTPException(status_code=400, detail="この器具は工作室内専用です。")
    try:
        start = datetime.date.fromisoformat(start_day)
        end = datetime.date.fromisoformat(end_day)
    except ValueError:
        raise HTTPException(status_code=400, detail="日付の形式が正しくありません。")
    if start < datetime.datetime.now(ctx.JST).date() or end < start or (end - start).days + 1 > 7:
        raise HTTPException(status_code=400, detail="利用期間は最長7日間で指定してください。")
    availability = takeout_availability(item, start, end)
    return {"count": item["count"], "available": availability["available"]}


@router.get("/equipment-room-availability")
async def EquipmentRoomAvailability(equipment_id: str, day: str):
    item = find_equipment(load_equipment_catalog(), equipment_id=equipment_id)
    if item is None:
        raise HTTPException(status_code=404, detail="器具が見つかりません。")
    try:
        use_day = datetime.date.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=400, detail="日付の形式が正しくありません。")
    if use_day < datetime.datetime.now(ctx.JST).date():
        raise HTTPException(status_code=400, detail="過去の日付は選択できません。")
    return {"count": item["count"], "day": day, "slots": room_slot_availability(item, use_day)}


@router.post("/equipment-room-reservation")
async def CreateEquipmentRoomReservation(
    request: Request,
    equipment_id: list[str] = Form(...),
    use_day: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    quantity: list[int] = Form(...),
    purpose: str = Form(...),
    note: str = Form("")
):
    if request.session.get("user_login") is not True or not request.session.get("user_id"):
        raise HTTPException(status_code=401, detail="ログインが必要です。")
    selection = resolve_equipment_selection(load_equipment_catalog(), equipment_id, quantity, "in_room")
    try:
        reservation_day = datetime.date.fromisoformat(use_day)
        parsed_start = datetime.datetime.strptime(start_time, "%H:%M").time()
        parsed_end = datetime.datetime.strptime(end_time, "%H:%M").time()
    except ValueError:
        raise HTTPException(status_code=400, detail="予約日時が正しくありません。")
    reservation_start = datetime.datetime.combine(reservation_day, parsed_start, tzinfo=ctx.JST)
    duration_minutes = (
        datetime.datetime.combine(reservation_day, parsed_end, tzinfo=ctx.JST) - reservation_start
    ).total_seconds() // 60
    if (
        reservation_start < datetime.datetime.now(ctx.JST) or
        start_time != parsed_start.strftime("%H:%M") or
        end_time != parsed_end.strftime("%H:%M") or
        parsed_start < datetime.time(9, 0) or parsed_end > datetime.time(20, 30) or
        duration_minutes < 30 or duration_minutes % 30 != 0 or
        parsed_start.minute not in (0, 30) or parsed_end.minute not in (0, 30)
    ):
        raise HTTPException(status_code=400, detail="この時間帯は予約できません。")
    clean_purpose = purpose.strip()
    clean_note = note.strip()
    if not clean_purpose:
        raise HTTPException(status_code=400, detail="数量と使用目的を入力してください。")
    if len(clean_purpose) > 500 or len(clean_note) > 500:
        raise HTTPException(status_code=400, detail="使用目的と備考は500文字以内で入力してください。")

    user_id = request.session.get("user_id")
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
            shortages = []
            for item, item_quantity in selection:
                slots = room_slot_availability(item, reservation_day, db)
                selected_slots = [
                    slot for slot in slots
                    if slot["start_time"] < end_time and slot["end_time"] > start_time
                ]
                if not selected_slots or any(slot["closed"] for slot in selected_slots):
                    db.rollback()
                    raise HTTPException(status_code=400, detail="この時間帯は予約できません。")
                available = min(slot["available_quantity"] for slot in selected_slots)
                if item_quantity > available:
                    shortages.append((item["name"], available))
            if shortages:
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=shortage_detail("選択した時間帯は在庫が不足しています。", shortages)
                )
            reservation_ids = []
            rows = []
            for item, item_quantity in selection:
                reservation_ids.append(db.execute("""INSERT INTO equipment_room_reservation
                    (userid, equipment_id, equipment, use_day, start_time, end_time, quantity, purpose, note)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                        user_id, item["id"], item["name"], reservation_day.isoformat(),
                        start_time, end_time, item_quantity, clean_purpose, clean_note
                    )).lastrowid)
                rows.append({
                    "equipment": item["name"], "use_day": reservation_day.isoformat(),
                    "start_time": start_time, "end_time": end_time, "quantity": item_quantity
                })
            create_notification(
                db, user_id, "実験器具の予約を受け付けました",
                equipment_bulk_body("equipment_in_room", rows),
                "reservation_created", "equipment_in_room", reservation_ids[0]
            )
            db.commit()
        except HTTPException:
            raise
        except Exception:
            db.rollback()
            raise
    return {"result": True, "reservation_ids": reservation_ids}


@router.post("/mypage/equipment-room-reservation/{reservation_id}/cancel")
async def CancelEquipmentRoomReservation(request: Request, reservation_id: int):
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        db.row_factory = sqlite3.Row
        user_id = request.session.get("user_id")
        reservation = db.execute(
            "SELECT * FROM equipment_room_reservation WHERE id = ? AND userid = ?",
            (reservation_id, user_id)
        ).fetchone()
        if reservation is not None:
            deleted = db.execute(
                "DELETE FROM equipment_room_reservation WHERE id = ? AND userid = ?", (reservation_id, user_id)
            ).rowcount
            if deleted == 1:
                create_notification(
                    db, user_id, "実験器具の予約がキャンセルされました",
                    reservation_body("equipment_in_room", reservation), "reservation_cancelled",
                    "equipment_in_room", reservation_id
                )
        db.commit()
    return RedirectResponse("/mypage", status_code=303)
