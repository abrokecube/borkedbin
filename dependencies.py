from typing import Optional

from fastapi import Cookie, Depends, HTTPException, Request, status, Header
from sqlmodel import Session, select
from database import engine, ApiKey
import ratelimit

# Name of the HttpOnly cookie that holds a logged-in browser's API key.
AUTH_COOKIE_NAME = "bb_key"

# Values of the Sec-Fetch-Site request header that mean the request came from
# this site itself (or was typed into the address bar), not from another site.
_TRUSTED_FETCH_SITES = {"same-origin", "none"}


def get_session():
    with Session(engine) as session:
        yield session


def lookup_api_key(session: Session, key: Optional[str]) -> Optional[ApiKey]:
    if not key:
        return None
    return session.exec(select(ApiKey).where(ApiKey.key == key, ApiKey.is_active == True)).first()


def verify_api_key(
    request: Request,
    x_api_key: Optional[str] = Header(None),
    bb_key: Optional[str] = Cookie(None),
    session: Session = Depends(get_session),
):
    # An explicit header wins, so scripts and CLI clients behave as before.
    key = x_api_key or bb_key
    if not key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API Key header: X-API-Key",
        )

    if not x_api_key:
        # Cookie auth: browsers attach cookies automatically, so refuse requests
        # another site triggered. SameSite=Strict already blocks these; this is
        # a second layer for browsers that report where a request came from.
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site is not None and fetch_site not in _TRUSTED_FETCH_SITES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-site requests cannot use the login cookie",
            )

    ip = ratelimit.ensure_auth_allowed(request)
    key_record = lookup_api_key(session, key)
    if not key_record:
        ratelimit.auth_failures.record(ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or inactive API Key",
        )
    return key_record


def verify_upload_key(api_key: ApiKey = Depends(verify_api_key)) -> ApiKey:
    """verify_api_key plus the per-key upload rate limit."""
    wait = ratelimit.uploads.hit(str(api_key.id))
    if wait is not None:
        raise ratelimit.too_many_requests(
            wait, f"Upload rate limit reached. Try again in {wait} seconds."
        )
    return api_key


def check_upload_permission(api_key: ApiKey, content_type: str):
    if api_key.allowed_types != "*":
        allowed = [t.strip() for t in api_key.allowed_types.split(',')]
        if content_type not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"This API key does not have permission to upload '{content_type}' content."
            )
