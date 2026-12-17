"""多用户账号认证路由：免验证码注册/登录、记住密码（持久化会话）、自动分配唯一科研 ID。"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db.models import User, UserSession
from app.db.session import get_db

auth_router = APIRouter(prefix="/api/auth", tags=["auth"])

# 排除 0/O/1/I 等易混淆字符，生成 8 位字母+数字科研 ID（格式：SA-XXXXXXXX）
_RID_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_AVATAR_PALETTE = [
    "#2f5bd7", "#0a84ff", "#5856d6", "#af52de",
    "#0d9488", "#2f9e44", "#d97706", "#e11d48",
]
_USERNAME_RE = re.compile(r"^[\w\u4e00-\u9fff.-]{2,32}$")


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, digest_hex = stored.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(dk.hex(), digest_hex)
    except Exception:
        return False


def generate_research_id(db: Session) -> str:
    """生成全局唯一的科研 ID（类似微信号），如 SA-7K2M9Q4X。"""
    for _ in range(32):
        code = "".join(secrets.choice(_RID_ALPHABET) for _ in range(8))
        rid = f"SA-{code}"
        exists = db.scalar(select(User.id).where(User.research_id == rid))
        if not exists:
            return rid
    return f"SA-{secrets.token_hex(4).upper()}"


def _extract_token(request: Request) -> str:
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("X-Auth-Token") or "").strip()


def get_current_user_optional(request: Request, db: Session = Depends(get_db)) -> User | None:
    token = _extract_token(request)
    if not token:
        return None
    sess = db.get(UserSession, token)
    if not sess:
        return None
    if sess.expires_at and sess.expires_at < datetime.now():
        db.delete(sess)
        db.commit()
        return None
    return db.get(User, sess.user_id)


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_current_user_optional(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录账号")
    return user


def _create_session(db: Session, user_id: str, remember_me: bool) -> UserSession:
    ttl = timedelta(days=30) if remember_me else timedelta(hours=24)
    sess = UserSession(
        token=secrets.token_urlsafe(32),
        user_id=user_id,
        remember_me=1 if remember_me else 0,
        expires_at=datetime.now() + ttl,
    )
    db.add(sess)
    db.commit()
    return sess


class RegisterIn(BaseModel):
    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=4, max_length=128)
    nickname: str = Field(default="", max_length=64)
    remember_me: bool = True


class LoginIn(BaseModel):
    username: str = Field(..., min_length=2, max_length=64, description="支持账号名或科研 ID")
    password: str = Field(..., min_length=1, max_length=128)
    remember_me: bool = True


class ProfileUpdateIn(BaseModel):
    nickname: str = Field(default="", max_length=64)
    bio: str = Field(default="", max_length=200)


@auth_router.post("/register")
def register(body: RegisterIn, db: Session = Depends(get_db)):
    uname = body.username.strip()
    if not _USERNAME_RE.match(uname):
        raise HTTPException(status_code=400, detail="账号仅支持 2-32 位中英文、数字、下划线、点或短横线")
    if len(body.password) < 4:
        raise HTTPException(status_code=400, detail="密码至少 4 位")

    dup = db.scalar(select(User.id).where(User.username == uname))
    if dup:
        raise HTTPException(status_code=409, detail="该账号已被注册，请换一个或直接登录")

    user = User(
        username=uname,
        password_hash=hash_password(body.password),
        nickname=(body.nickname.strip() or uname)[:64],
        research_id=generate_research_id(db),
        avatar_color=secrets.choice(_AVATAR_PALETTE),
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    sess = _create_session(db, user.id, body.remember_me)
    return {
        "ok": True,
        "token": sess.token,
        "remember_me": bool(sess.remember_me),
        "user": user.to_public(),
    }


@auth_router.post("/login")
def login(body: LoginIn, db: Session = Depends(get_db)):
    ident = body.username.strip()
    if not ident:
        raise HTTPException(status_code=400, detail="请输入账号或科研 ID")

    ident_upper = ident.upper()
    rid_candidate = ident_upper if ident_upper.startswith("SA-") else f"SA-{ident_upper}"
    user = db.scalar(
        select(User).where(
            or_(
                User.username == ident,
                User.research_id == ident_upper,
                User.research_id == rid_candidate,
            )
        )
    )
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="账号或密码错误")

    sess = _create_session(db, user.id, body.remember_me)
    return {
        "ok": True,
        "token": sess.token,
        "remember_me": bool(sess.remember_me),
        "user": user.to_public(),
    }


@auth_router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    token = _extract_token(request)
    if token:
        sess = db.get(UserSession, token)
        if sess:
            db.delete(sess)
            db.commit()
    return {"ok": True}


@auth_router.get("/me")
def me(user: User | None = Depends(get_current_user_optional)):
    if not user:
        return {"ok": True, "authenticated": False, "user": None}
    return {"ok": True, "authenticated": True, "user": user.to_public()}


@auth_router.patch("/me")
def update_profile(
    body: ProfileUpdateIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    nick = body.nickname.strip()
    if nick:
        user.nickname = nick[:64]
    user.bio = body.bio.strip()[:200]
    db.commit()
    db.refresh(user)
    return {"ok": True, "user": user.to_public()}


@auth_router.get("/lookup")
def lookup_user(
    q: str = Query(..., min_length=2, max_length=64),
    db: Session = Depends(get_db),
):
    """按科研 ID（类似微信号）或精确账号名查找研究员，供加好友 / 拉群使用。"""
    key = q.strip()
    key_upper = key.upper()
    rid_candidate = key_upper if key_upper.startswith("SA-") else f"SA-{key_upper}"
    user = db.scalar(
        select(User).where(
            or_(
                User.research_id == key_upper,
                User.research_id == rid_candidate,
                User.username == key,
            )
        )
    )
    if not user:
        return {"ok": True, "found": False, "user": None}
    return {"ok": True, "found": True, "user": user.to_public()}
