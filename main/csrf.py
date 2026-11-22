"""CSRFトークンの発行と検証（セッションに保存する方式）を1か所にまとめたもの。

画面ごとにセッションのキー名を分けているため、キー名は呼び出し側が渡す。
"""
import secrets

from fastapi import HTTPException

DEFAULT_MESSAGE = "画面を再読み込みしてください。"


def issue_csrf_token(request, key):
    """セッションのトークンを返す。なければ新しく作って保存する。"""
    token = request.session.get(key)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[key] = token
    return token


def is_valid_csrf(request, token, key):
    """送られてきたトークンがセッションのものと一致するか。"""
    expected = request.session.get(key, "")
    if not expected or not isinstance(token, str) or not token:
        return False
    return secrets.compare_digest(str(expected).encode(), token.encode())


def require_csrf(request, token, key, message=DEFAULT_MESSAGE):
    """不一致なら 403 を送出する。"""
    if not is_valid_csrf(request, token, key):
        raise HTTPException(403, message)
