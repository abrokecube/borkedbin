import os
from fastapi import FastAPI, Depends, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlmodel import Session, select
from sqlalchemy import desc
from typing import List

from database import ContentItem, ApiKey, get_session
from utils import StaticAssets, generate_unique_short_id
from config import settings

app = FastAPI(title="BorkedBin - Admin")

assets = StaticAssets(
    {
        "/theme.css": "static/theme.css",
        "/styles.css": "static/admin_styles.css",
    }
)

templates = Jinja2Templates(directory="templates")
templates.env.globals["asset"] = assets.url

@app.exception_handler(404)
async def custom_404_handler(request: Request, exc: StarletteHTTPException):
    return HTMLResponse(assets.render_page("static/404.html"), status_code=404, headers={"Cache-Control": "public, max-age=3600"})

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def admin_dashboard(request: Request, session: Session = Depends(get_session)):
    items = session.exec(select(ContentItem).order_by(desc(ContentItem.created_at))).all()  # type: ignore
    keys = session.exec(select(ApiKey).order_by(desc(ApiKey.created_at))).all()  # type: ignore
    
    # Calculate some basic stats
    total_items = len(items)
    total_keys = len(keys)
    active_keys = sum(1 for k in keys if k.is_active)
    
    response = templates.TemplateResponse(request, "admin.html", {
        "request": request,
        "items": items,
        "keys": keys,
        "stats": {
            "total_items": total_items,
            "total_keys": total_keys,
            "active_keys": active_keys
        },
        "base_url": settings.public_base_url.strip("/")   
    })
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response

@app.get("/styles.css", include_in_schema=False)
async def get_styles_css():
    return FileResponse("static/admin_styles.css", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/theme.css", include_in_schema=False)
async def get_theme_css():
    return FileResponse(
        "static/theme.css", headers={"Cache-Control": "public, max-age=3600"}
    )

@app.get("/favicon.ico", include_in_schema=False)
async def get_favicon():
    return FileResponse(
        "static/favicon_admin.ico", headers={"Cache-Control": "public, max-age=3600"}
    )

@app.post("/items/{item_id}/delete")
async def delete_item(item_id: str, session: Session = Depends(get_session)):
    item = session.get(ContentItem, item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
        
    # Delete file from disk if it exists
    if item.file_path and os.path.exists(item.file_path):
        try:
            os.remove(item.file_path)
        except OSError:
            pass # Best effort
            
    session.delete(item)
    session.commit()
    return RedirectResponse(url="/", status_code=303)

def _api_key_exists(session: Session, candidate: str) -> bool:
    return session.exec(select(ApiKey).where(ApiKey.key == candidate)).first() is not None


@app.post("/keys/create")
async def create_key(
    name: str = Form(...), 
    allow_all: bool = Form(False),
    allowed_types_list: List[str] = Form(default=[]),
    session: Session = Depends(get_session)
):
    new_key = generate_unique_short_id(lambda candidate: _api_key_exists(session, candidate), 32)  # longer for API keys
    allowed_types_str = "*" if allow_all else ",".join(allowed_types_list)
    key_record = ApiKey(key=new_key, name=name, allowed_types=allowed_types_str)
    session.add(key_record)
    session.commit()
    return RedirectResponse(url="/", status_code=303)

@app.get("/api/admin/keys/{key_id}")
async def get_key_data(key_id: int, session: Session = Depends(get_session)):
    key_record = session.get(ApiKey, key_id)
    if not key_record:
        raise HTTPException(status_code=404, detail="Key not found")
    return {
        "id": key_record.id,
        "name": key_record.name,
        "allowed_types": key_record.allowed_types
    }

@app.get("/keys/{key_id}/edit", include_in_schema=False)
async def edit_key_page(key_id: int):
    return HTMLResponse(assets.render_page("static/edit_key.html"), headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

@app.post("/keys/{key_id}/edit")
async def edit_key_post(
    key_id: int,
    name: str = Form(...), 
    allow_all: bool = Form(False),
    allowed_types_list: List[str] = Form(default=[]),
    session: Session = Depends(get_session)
):
    key_record = session.get(ApiKey, key_id)
    if not key_record:
        raise HTTPException(status_code=404, detail="Key not found")
        
    key_record.name = name
    key_record.allowed_types = "*" if allow_all else ",".join(allowed_types_list)
    
    session.add(key_record)
    session.commit()
    return RedirectResponse(url="/", status_code=303)

@app.post("/keys/{key_id}/toggle")
async def toggle_key(key_id: int, session: Session = Depends(get_session)):
    key_record = session.get(ApiKey, key_id)
    if not key_record:
        raise HTTPException(status_code=404, detail="Key not found")
        
    key_record.is_active = not key_record.is_active
    session.add(key_record)
    session.commit()
    return RedirectResponse(url="/", status_code=303)

@app.post("/keys/{key_id}/delete")
async def delete_key(key_id: int, session: Session = Depends(get_session)):
    key_record = session.get(ApiKey, key_id)
    if not key_record:
        raise HTTPException(status_code=404, detail="Key not found")
        
    session.delete(key_record)
    session.commit()
    return RedirectResponse(url="/", status_code=303)
