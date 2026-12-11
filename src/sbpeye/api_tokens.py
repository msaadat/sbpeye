"""Bearer tokens for the MCP server (`docs/MCP_SERVER_PLAN.md` §4).

A token belongs to a user and stands in for that user's session cookie, but only on the
paths in `BEARER_PATHS`: the MCP endpoint and the three routes that serve the original
files `get_file` links to. Everywhere else a bearer token is refused, so a token issued for
read-only corpus access cannot reach settings, sync or the admin console.

The secret is shown once, at creation, and stored as a SHA-256. It is looked up on every
request — not cached — so revoking one takes effect on the next call, the same reason
`resolve_request_user` re-reads the user behind a cookie every time.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from .models import ApiToken, User

TOKEN_PREFIX = "sbpe_"
MCP_SCOPE = "mcp:read"
# How stale `last_used_at` may get before a request rewrites it. Writing on every call
# would turn each MCP request into a write against the app database.
_LAST_USED_RESOLUTION = timedelta(minutes=1)

# Paths a bearer token may reach. Anchored: `/api/laws/x/file/../settings` is not a match.
BEARER_PATHS = (
    re.compile(r"^/mcp/?$"),
    re.compile(r"^/api/circulars/[^/]+/document$"),
    re.compile(r"^/api/documents/[^/]+/content$"),
    re.compile(r"^/api/laws/[^/]+/file$"),
)


def bearer_path_allowed(path: str) -> bool:
    return any(pattern.match(path) for pattern in BEARER_PATHS)


def is_mcp_path(path: str) -> bool:
    return BEARER_PATHS[0].match(path) is not None


def hash_token(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TokenIdentity:
    """Who a bearer request is: detached from the session that looked it up."""

    token_id: str
    token_name: str
    user: User


def create_token(app_db: Session, user: User, name: str) -> tuple[ApiToken, str]:
    """Issue a token. Returns the row and the secret, which is never retrievable again."""
    name = (name or "").strip()
    if not name:
        raise ValueError("A token needs a name, e.g. the project that will use it.")
    secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
    row = ApiToken(
        id=str(uuid.uuid4()),
        user_id=user.id,
        name=name[:120],
        token_hash=hash_token(secret),
        prefix=secret[: len(TOKEN_PREFIX) + 6],
        scopes=json.dumps([MCP_SCOPE]),
        created_at=datetime.utcnow(),
    )
    app_db.add(row)
    app_db.commit()
    app_db.refresh(row)
    return row, secret


def list_tokens(app_db: Session, user: User | None = None) -> list[ApiToken]:
    query = app_db.query(ApiToken)
    if user is not None:
        query = query.filter(ApiToken.user_id == user.id)
    return query.order_by(ApiToken.created_at.desc()).all()


def revoke_token(app_db: Session, token_id: str) -> ApiToken | None:
    row = app_db.get(ApiToken, token_id)
    if row is None:
        return None
    if row.revoked_at is None:
        row.revoked_at = datetime.utcnow()
        app_db.commit()
    return row


def token_payload(row: ApiToken) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "prefix": row.prefix,
        "user_id": row.user_id,
        "user_email": row.user.email if row.user is not None else None,
        "scopes": json.loads(row.scopes or "[]"),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
    }


def bearer_secret(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def resolve_token(app_db: Session, secret: str) -> TokenIdentity | None:
    """The live token a secret names, with its user, or ``None``."""
    row = app_db.query(ApiToken).filter(ApiToken.token_hash == hash_token(secret)).first()
    if row is None or row.revoked_at is not None:
        return None
    if MCP_SCOPE not in json.loads(row.scopes or "[]"):
        return None
    user = app_db.get(User, row.user_id)
    if user is None:
        return None
    now = datetime.utcnow()
    if row.last_used_at is None or now - row.last_used_at > _LAST_USED_RESOLUTION:
        row.last_used_at = now
        app_db.commit()
        app_db.refresh(user)
    app_db.expunge(user)
    return TokenIdentity(token_id=row.id, token_name=row.name, user=user)


def resolve_request_token(authorization: str | None) -> TokenIdentity | None:
    """`resolve_token` with its own app-database session, for the middleware."""
    from .database import AppSessionLocal

    secret = bearer_secret(authorization)
    if secret is None:
        return None
    app_db = AppSessionLocal()
    try:
        return resolve_token(app_db, secret)
    finally:
        app_db.close()
