"""コミュニティ（投稿・いいね・削除）の画面とAPI。"""
from contextlib import closing
from csrf import is_valid_csrf
from csrf import issue_csrf_token
from fastapi import Form
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from urllib.parse import urlencode
import datetime
import sqlite3
from app_context import ctx
from mypage_routes import profile_image_url
from fastapi import APIRouter

router = APIRouter()


COMMUNITY_PAGE_SIZE = 20


def community_now():
    return datetime.datetime.now(ctx.JST).isoformat(timespec="seconds")


def delete_community_subtrees(db, root_ids):
    root_ids = list(dict.fromkeys(root_ids))
    if not root_ids:
        return 0
    placeholders = ",".join("?" for _ in root_ids)
    rows = db.execute(
        f"""
        WITH RECURSIVE tree(id, depth) AS (
            SELECT id, 0 FROM community_post WHERE id IN ({placeholders})
            UNION ALL
            SELECT p.id, tree.depth + 1
            FROM community_post p JOIN tree ON p.parent_id = tree.id
        )
        SELECT id, MAX(depth) FROM tree GROUP BY id ORDER BY MAX(depth) DESC
        """,
        root_ids
    ).fetchall()
    post_ids = [row[0] for row in rows]
    if not post_ids:
        return 0
    delete_placeholders = ",".join("?" for _ in post_ids)
    db.execute(
        f"DELETE FROM community_like WHERE post_id IN ({delete_placeholders})",
        post_ids
    )
    for post_id in post_ids:
        db.execute("DELETE FROM community_post WHERE id = ?", (post_id,))
    return len(post_ids)


def cleanup_deleted_community_posts(db):
    deleted_ids = [
        row[0] for row in db.execute(
            "SELECT id FROM community_post WHERE deleted_at IS NOT NULL"
        ).fetchall()
    ]
    return delete_community_subtrees(db, deleted_ids)


def validate_community_content(content):
    if not isinstance(content, str) or not content.strip():
        return "本文を入力してください。"
    if len(content) > 200:
        return "本文は200文字以内で入力してください。"
    return None


def community_csrf_token(request):
    return issue_csrf_token(request, "community_csrf_token")


def valid_community_csrf(request, token):
    return is_valid_csrf(request, token, "community_csrf_token")


def community_post_payloads(db, root_ids, user_id=None):
    if not root_ids:
        return []
    placeholders = ",".join("?" for _ in root_ids)
    rows = db.execute(
        f"""
        WITH RECURSIVE tree(id, user_id, parent_id, content, created_at) AS (
            SELECT id, user_id, parent_id, content, created_at
            FROM community_post WHERE id IN ({placeholders}) AND deleted_at IS NULL
            UNION ALL
            SELECT p.id, p.user_id, p.parent_id, p.content, p.created_at
            FROM community_post p JOIN tree t ON p.parent_id = t.id
            WHERE p.deleted_at IS NULL
        )
        SELECT tree.id, tree.user_id, tree.parent_id, tree.content,
               tree.created_at,
               COUNT(community_like.id) AS like_count,
               MAX(CASE WHEN community_like.user_id = ? THEN 1 ELSE 0 END) AS liked,
               (SELECT student.profile_image FROM student
                WHERE student.id = tree.user_id LIMIT 1) AS profile_image
        FROM tree LEFT JOIN community_like ON community_like.post_id = tree.id
        GROUP BY tree.id
        ORDER BY tree.created_at ASC, tree.id ASC
        """,
        [*root_ids, user_id or ""]
    ).fetchall()
    by_id = {}
    for row in rows:
        try:
            displayed_at = datetime.datetime.fromisoformat(row[4]).astimezone(ctx.JST).strftime("%Y/%m/%d %H:%M")
        except ValueError:
            displayed_at = row[4]
        by_id[row[0]] = {
            "id": row[0],
            "user_id": row[1],
            "parent_id": row[2],
            "content": row[3],
            "created_at": displayed_at,
            "like_count": row[5],
            "liked": bool(row[6]),
            "profile_image_url": profile_image_url(row[7]),
            "can_delete": bool(user_id and row[1] == user_id),
            "replies": []
        }
    roots = []
    for item in by_id.values():
        if item["parent_id"] in by_id:
            by_id[item["parent_id"]]["replies"].append(item)
        else:
            roots.append(item)
    roots.sort(key=lambda item: item["id"], reverse=True)
    return roots


@router.get("/community", response_class=HTMLResponse)
async def CommunityPage(request: Request):
    return ctx.templates.TemplateResponse(
        request=request,
        name="community.html",
        context={
            "request": request,
            "user_id": request.session.get("user_id"),
            "csrf_token": community_csrf_token(request)
        }
    )


@router.get("/community/posts")
async def CommunityPosts(request: Request, before_id: int = None):
    user_id = request.session.get("user_id")
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        if before_id is None:
            rows = db.execute(
                "SELECT id FROM community_post WHERE parent_id IS NULL AND deleted_at IS NULL ORDER BY id DESC LIMIT ?",
                (COMMUNITY_PAGE_SIZE + 1,)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT id FROM community_post WHERE parent_id IS NULL AND deleted_at IS NULL AND id < ? ORDER BY id DESC LIMIT ?",
                (before_id, COMMUNITY_PAGE_SIZE + 1)
            ).fetchall()
        has_more = len(rows) > COMMUNITY_PAGE_SIZE
        root_ids = [row[0] for row in rows[:COMMUNITY_PAGE_SIZE]]
        posts = community_post_payloads(db, root_ids, user_id)
    return JSONResponse({
        "posts": posts,
        "next_cursor": root_ids[-1] if has_more and root_ids else None,
        "has_more": has_more
    })


@router.post("/community/posts")
async def CreateCommunityPost(
    request: Request,
    content: str = Form(...),
    parent_id: int = Form(None),
    csrf_token: str = Form(...)
):
    user_id = request.session.get("user_id")
    if request.session.get("user_login") is not True or not user_id:
        return JSONResponse({"error": "ログインが必要です。"}, status_code=401)
    if not valid_community_csrf(request, csrf_token):
        return JSONResponse({"error": "操作を確認できませんでした。"}, status_code=403)
    error = validate_community_content(content)
    if error:
        return JSONResponse({"error": error}, status_code=422)

    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
        db.execute("BEGIN IMMEDIATE")
        if parent_id is not None:
            parent = db.execute(
                "SELECT id FROM community_post WHERE id = ? AND deleted_at IS NULL",
                (parent_id,)
            ).fetchone()
            if parent is None:
                db.rollback()
                return JSONResponse({"error": "返信先の投稿が見つかりません。"}, status_code=404)
        created_at = community_now()
        post_id = db.execute(
            "INSERT INTO community_post (user_id, parent_id, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, parent_id, content, created_at)
        ).lastrowid
        db.commit()
        post = community_post_payloads(db, [post_id], user_id)[0]
    return JSONResponse({"post": post}, status_code=201)


@router.post("/community/posts/{post_id}/like")
async def ToggleCommunityLike(
    request: Request,
    post_id: int,
    csrf_token: str = Form(...)
):
    user_id = request.session.get("user_id")
    if request.session.get("user_login") is not True or not user_id:
        return JSONResponse({"error": "ログインが必要です。"}, status_code=401)
    if not valid_community_csrf(request, csrf_token):
        return JSONResponse({"error": "操作を確認できませんでした。"}, status_code=403)
    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
        db.execute("BEGIN IMMEDIATE")
        post = db.execute(
            "SELECT id FROM community_post WHERE id = ? AND deleted_at IS NULL", (post_id,)
        ).fetchone()
        if post is None:
            db.rollback()
            return JSONResponse({"error": "投稿が見つかりません。"}, status_code=404)
        existing = db.execute(
            "SELECT id FROM community_like WHERE post_id = ? AND user_id = ?",
            (post_id, user_id)
        ).fetchone()
        if existing:
            db.execute("DELETE FROM community_like WHERE id = ?", (existing[0],))
            liked = False
        else:
            db.execute(
                "INSERT OR IGNORE INTO community_like (post_id, user_id, created_at) VALUES (?, ?, ?)",
                (post_id, user_id, community_now())
            )
            liked = True
        count = db.execute(
            "SELECT COUNT(*) FROM community_like WHERE post_id = ?", (post_id,)
        ).fetchone()[0]
        db.commit()
    return JSONResponse({"liked": liked, "like_count": count})


@router.post("/community/posts/{post_id}/delete")
async def DeleteCommunityPost(
    request: Request,
    post_id: int,
    csrf_token: str = Form(...)
):
    user_id = request.session.get("user_id")
    if request.session.get("user_login") is not True or not user_id:
        return JSONResponse({"error": "ログインが必要です。"}, status_code=401)
    if not valid_community_csrf(request, csrf_token):
        return JSONResponse({"error": "操作を確認できませんでした。"}, status_code=403)
    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
        db.execute("BEGIN IMMEDIATE")
        target = db.execute(
            "SELECT id FROM community_post WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
            (post_id, user_id)
        ).fetchone()
        if target is None:
            db.rollback()
            return JSONResponse({"error": "削除できる投稿が見つかりません。"}, status_code=403)
        delete_community_subtrees(db, [post_id])
        db.commit()
    return JSONResponse({"deleted": True})


@router.get("/admin/community", response_class=HTMLResponse)
async def AdminCommunityPage(request: Request, page: int = 1):
    if request.session.get("admin_login") is not True:
        return RedirectResponse("/admin/login", status_code=303)
    safe_page = max(page, 1)
    per_page = 50
    with closing(sqlite3.connect(ctx.DATABASE_PATH)) as db:
        total = db.execute(
            "SELECT COUNT(*) FROM community_post WHERE deleted_at IS NULL"
        ).fetchone()[0]
        posts = db.execute(
            """
            SELECT p.id, p.user_id, p.parent_id, p.content, p.created_at,
                   COUNT(l.id) AS like_count
            FROM community_post p LEFT JOIN community_like l ON l.post_id = p.id
            WHERE p.deleted_at IS NULL
            GROUP BY p.id ORDER BY p.id DESC LIMIT ? OFFSET ?
            """,
            (per_page, (safe_page - 1) * per_page)
        ).fetchall()
    return ctx.templates.TemplateResponse(
        request=request,
        name="admin/community.html",
        context={
            "request": request,
            "admin_id": request.session.get("admin_id"),
            "posts": posts,
            "page": safe_page,
            "has_previous": safe_page > 1,
            "has_next": safe_page * per_page < total,
            "csrf_token": community_csrf_token(request),
            "notice": request.session.pop("community_admin_notice", None)
        }
    )


@router.post("/admin/community/{post_id}/delete")
async def AdminDeleteCommunityPost(
    request: Request,
    post_id: int,
    csrf_token: str = Form(...),
    return_page: int = Form(1)
):
    redirect_url = "/admin/community?" + urlencode({"page": max(return_page, 1)})
    if request.session.get("admin_login") is not True:
        return RedirectResponse("/admin/login", status_code=303)
    if not valid_community_csrf(request, csrf_token):
        request.session["community_admin_notice"] = {"type": "error", "message": "操作を確認できませんでした。"}
        return RedirectResponse(redirect_url, status_code=303)
    with closing(sqlite3.connect(ctx.DATABASE_PATH, timeout=10)) as db:
        db.execute("BEGIN IMMEDIATE")
        target = db.execute(
            "SELECT id FROM community_post WHERE id = ? AND deleted_at IS NULL",
            (post_id,)
        ).fetchone()
        changed = bool(target)
        if changed:
            delete_community_subtrees(db, [post_id])
        db.commit()
    request.session["community_admin_notice"] = {
        "type": "success" if changed else "error",
        "message": "投稿を削除しました。" if changed else "削除対象の投稿が見つかりませんでした。"
    }
    return RedirectResponse(redirect_url, status_code=303)
