import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.models import User

bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    id: str
    role: str


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def issue_token(user_id: str, role: str) -> str:
    now = int(time.time())
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps({"sub": user_id, "role": role, "iat": now, "exp": now + settings.jwt_ttl_seconds}, separators=(",", ":")).encode())
    message = f"{header}.{payload}".encode()
    signature = _b64(hmac.new(settings.jwt_secret.encode(), message, hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def decode_token(token: str) -> dict:
    try:
        header, payload, signature = token.split(".")
        message = f"{header}.{payload}".encode()
        expected = _b64(hmac.new(settings.jwt_secret.encode(), message, hashlib.sha256).digest())
        if not hmac.compare_digest(expected, signature):
            raise ValueError("bad signature")
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if data.get("exp", 0) <= int(time.time()):
            raise ValueError("expired")
        if not data.get("sub") or data.get("role") not in {"customer", "restaurant", "rider", "admin"}:
            raise ValueError("invalid claims")
        return data
    except Exception as exc:
        raise HTTPException(status_code=401, detail={"code": "invalid_token", "message": "Bearer token is invalid or expired"}) from exc


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def current_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> Principal:
    if not credentials:
        raise HTTPException(status_code=401, detail={"code": "authentication_required", "message": "A bearer token is required"})
    if settings.admin_token and hmac.compare_digest(credentials.credentials, settings.admin_token):
        return Principal(id="env-admin", role="admin")
    claims = decode_token(credentials.credentials)
    user = db.get(User, claims["sub"])
    if not user or not user.active or user.role != claims["role"]:
        raise HTTPException(status_code=401, detail={"code": "invalid_token", "message": "Token subject is not an active actor"})
    return Principal(id=user.id, role=user.role)


def require_roles(*roles: str):
    def dependency(principal: Principal = Depends(current_principal)) -> Principal:
        if principal.role not in roles:
            raise HTTPException(status_code=403, detail={"code": "forbidden", "message": "This role cannot perform the requested action"})
        return principal

    return dependency
