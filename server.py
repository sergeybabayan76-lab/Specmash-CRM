"""
FastAPI Backend Server for СТО Спецмаш CRM.
Powered by local PostgreSQL with real-time WebSockets synchronization for Kanban board.
"""

import os
import csv
import io
import json
import time
import uuid
import base64
import threading
from datetime import datetime
from typing import Optional, List, Dict, Any

from fastapi import FastAPI, HTTPException, Query, UploadFile, File, Form, Response, Request, WebSocket, WebSocketDisconnect, Header
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, RedirectResponse, JSONResponse, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

# Openpyxl for Excel .xlsx export
try:
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
except ImportError:
    openpyxl = None

# Load environment variables from .env if present
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import database

# Initialize database on startup
database.init_db()

app = FastAPI(title="СТО Спецмаш CRM API", version="1.2.2")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def enforce_blocked_users_middleware(request: Request, call_next):
    path = request.url.path or ""
    if request.method != "OPTIONS" and path.startswith("/api/") and path not in ("/api/auth/login", "/api/health"):
        raw_uid = (request.headers.get("x-user-id") or "").strip()
        if raw_uid.isdigit() and await run_in_threadpool(database.is_user_blocked, int(raw_uid)):
            online_users.pop(raw_uid, None)
            raw_uname = (request.headers.get("x-user-name") or "").strip().lower()
            if raw_uname:
                online_users.pop(raw_uname, None)
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "Ваш доступ к программе заблокирован администратором",
                    "code": "USER_BLOCKED",
                    "blocked": True,
                },
            )
    return await call_next(request)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
UPLOADS_DIR = os.path.join(STATIC_DIR, "uploads")
try:
    os.makedirs(STATIC_DIR, exist_ok=True)
    os.makedirs(UPLOADS_DIR, exist_ok=True)
except Exception:
    pass

# ----------------- WebSocket Connection Manager & Online Presence -----------------

ONLINE_TIMEOUT_SECONDS = 45
online_users: Dict[str, float] = {}

class KanbanConnectionManager:
    """Manages active WebSocket connections for live Kanban board updates across users."""
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        dead_connections = []
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception:
                dead_connections.append(connection)
        for dead in dead_connections:
            self.disconnect(dead)

manager = KanbanConnectionManager()

@app.websocket("/ws/kanban")
async def websocket_kanban_endpoint(websocket: WebSocket, user_id: Optional[str] = None, username: Optional[str] = None):
    await manager.connect(websocket)
    if user_id and str(user_id).strip().isdigit() and database.is_user_blocked(int(str(user_id).strip()), force_refresh=True):
        try:
            await websocket.send_json({
                "type": "user_blocked",
                "user_id": int(str(user_id).strip()),
                "detail": "Ваш доступ к программе заблокирован администратором",
            })
            await websocket.close(code=4003)
        except Exception:
            pass
        manager.disconnect(websocket)
        return
    now = time.time()
    if user_id:
        online_users[str(user_id)] = now
    if username:
        online_users[str(username).lower().strip()] = now
    try:
        while True:
            data = await websocket.receive_text()
            try:
                msg = json.loads(data)
                now = time.time()
                m_uid = msg.get("user_id") or user_id
                m_uname = (msg.get("username") or username or "").lower().strip()
                if m_uid and str(m_uid).strip().isdigit() and database.is_user_blocked(int(str(m_uid).strip())):
                    online_users.pop(str(m_uid).strip(), None)
                    if m_uname:
                        online_users.pop(m_uname, None)
                    await websocket.send_json({
                        "type": "user_blocked",
                        "user_id": int(str(m_uid).strip()),
                        "detail": "Ваш доступ к программе заблокирован администратором",
                    })
                    await websocket.close(code=4003)
                    break
                if m_uid:
                    online_users[str(m_uid)] = now
                if m_uname:
                    online_users[m_uname] = now

                mtype = msg.get("type")
                if mtype == "ping":
                    await websocket.send_json({"type": "pong", "timestamp": datetime.now().isoformat()})
                elif mtype in ("deal_moved", "deal_stage_updated", "stage_changed"):
                    deal_id = msg.get("deal_id")
                    new_stage = msg.get("stage")
                    if deal_id and new_stage:
                        try:
                            database.update_deal_stage(int(deal_id), str(new_stage))
                        except Exception as e:
                            print(f"[WS Stage Update Error] {e}")
                    await manager.broadcast(msg)
            except Exception:
                pass
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception:
        manager.disconnect(websocket)

class HeartbeatPayload(BaseModel):
    user_id: Optional[int] = None
    username: Optional[str] = None

@app.post("/api/users/heartbeat")
def user_heartbeat(
    payload: Optional[HeartbeatPayload] = None,
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    x_username: Optional[str] = Header(None, alias="X-User-Name"),
):
    now = time.time()
    uid = str(payload.user_id) if (payload and payload.user_id) else (str(x_user_id) if x_user_id else None)
    uname = ((payload.username if (payload and payload.username) else x_username) or "").strip().lower()
    if uid and uid.isdigit() and database.is_user_blocked(int(uid), force_refresh=True):
        online_users.pop(uid, None)
        if uname:
            online_users.pop(uname, None)
        return JSONResponse(
            status_code=403,
            content={
                "status": "blocked",
                "blocked": True,
                "code": "USER_BLOCKED",
                "detail": "Ваш доступ к программе заблокирован администратором",
            },
        )
    if uid:
        online_users[uid] = now
    if uname:
        online_users[uname] = now
    return {"status": "ok", "blocked": False, "timestamp": now}

@app.get("/api/users/online")
def get_online_users():
    now = time.time()
    active_ids = [k for k, v in list(online_users.items()) if (now - v) <= ONLINE_TIMEOUT_SECONDS]
    return {"online": active_ids}

@app.get("/api/health")
def health_check():
    """Diagnostic endpoint for the local PostgreSQL connection."""
    conn_info = database.check_connection()
    return {
        "status": "ok" if conn_info.get("connected") else "warning",
        "database": conn_info,
        "environment_variables_configured": {
            "DATABASE_URL": bool(database.get_database_url()),
        },
        "server_time": datetime.now().isoformat()
    }

@app.get("/api/realtime/config")
def get_realtime_config():
    """Realtime is provided by the application's FastAPI WebSocket."""
    return {"enabled": False, "provider": "fastapi"}

# ----------------- Pydantic Models -----------------

class LoginRequest(BaseModel):
    username: str
    password: str

class UserCreate(BaseModel):
    username: str
    password: str
    full_name: str
    role: str = "mechanic"
    phone: Optional[str] = ""

class UserUpdate(BaseModel):
    full_name: str
    role: str
    phone: Optional[str] = ""
    password: Optional[str] = None

class FullSettingsUpdate(BaseModel):
    company_name: Optional[str] = None
    company_slogan: Optional[str] = None
    company_phone: Optional[str] = None
    company_email: Optional[str] = None
    company_address: Optional[str] = None
    company_tin: Optional[str] = None
    currency: Optional[str] = None
    default_responsible: Optional[str] = None
    warranty_months: Optional[str] = None
    logo_url: Optional[str] = None
    auth_icon: Optional[str] = "wrench"
    auth_logo_url: Optional[str] = None

class ClientCreate(BaseModel):
    name: str
    position: Optional[str] = ""
    priority_category: Optional[str] = "standard"
    interested_equipment_types: Optional[List[str]] = None
    company: Optional[str] = ""
    phone: Optional[str] = ""
    email: Optional[str] = ""
    address: Optional[str] = ""
    notes: Optional[str] = ""
    inn: Optional[str] = ""
    bank_name: Optional[str] = ""
    bank_account: Optional[str] = ""
    secondary_contact: Optional[str] = ""
    contacts: Optional[List[Dict[str, Any]]] = None

class ClientMergeRequest(BaseModel):
    source_client_id: int
    target_client_id: int
    merged_data: Optional[Dict[str, Any]] = None

class EquipmentCreate(BaseModel):
    client_id: Optional[int] = None
    name: str
    category: str
    serial_vin: Optional[str] = ""
    license_plate: Optional[str] = ""
    year: Optional[int] = None
    operating_hours: Optional[str] = ""
    status: Optional[str] = "Исправна"
    notes: Optional[str] = ""

class SalesEquipmentCreate(BaseModel):
    name: str
    category: Optional[str] = "Спецтехника"
    sku_code: Optional[str] = ""
    selling_price: Optional[Any] = 0.0
    currency: Optional[str] = "AMD"
    vat_rate: Optional[int] = 20
    vat_mode: Optional[str] = "included"
    notes: Optional[str] = ""

class PartCreate(BaseModel):
    sku: str
    name: str
    category: str
    quantity: Any = 0.0
    qty_main: Optional[Any] = None
    qty_showcase: Optional[Any] = None
    qty_dealer1: Optional[Any] = None
    warehouse_stocks: Optional[Dict[str, Any]] = None
    warehouse: Optional[str] = "main"
    min_threshold: Any = 2.0
    purchase_price: float = 0.0
    selling_price: float = 0.0
    location: Optional[str] = ""

class PartStockAdjust(BaseModel):
    quantity_change: Any
    warehouse: Optional[str] = "main"
    comment: Optional[str] = "Корректировка остатка"

class DealCreate(BaseModel):
    title: str
    client_id: Optional[int] = None
    equipment_id: Optional[int] = None
    sales_equipment_id: Optional[int] = None
    sales_equipment_name: Optional[str] = ""
    sales_items: Optional[List[Dict[str, Any]]] = None
    currency: Optional[str] = "AMD"
    discount: Optional[float] = 0.0
    bank_name: Optional[str] = ""
    created_at: Optional[str] = None
    deal_type: Optional[str] = "service"
    service_type: Optional[str] = "service"
    closing_outcome: Optional[str] = "success"
    stage: str = "new"
    amount: float = 0.0
    labor_cost: float = 0.0
    cost: float = 0.0
    priority: str = "normal"
    responsible: str = "Мастер-приемщик"
    description: Optional[str] = ""
    deadline: Optional[str] = ""

class DealStageUpdate(BaseModel):
    stage: str
    closing_outcome: Optional[str] = None

class TaskUpdate(BaseModel):
    title: Optional[str] = None
    due_date: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None
    deal_id: Optional[int] = None
    client_id: Optional[int] = None
    responsible: Optional[str] = None
    notes: Optional[str] = None
    remind: Optional[int] = None

class WhatsAppConfigUpdate(BaseModel):
    whatsapp_phone_number_id: Optional[str] = ""
    phone_number_id: Optional[str] = None
    whatsapp_waba_id: Optional[str] = ""
    waba_id: Optional[str] = None
    whatsapp_access_token: Optional[str] = ""
    access_token: Optional[str] = None
    whatsapp_sender_name: Optional[str] = ""
    sender_name: Optional[str] = None
    whatsapp_verify_token: Optional[str] = ""
    verify_token: Optional[str] = None

class WhatsAppSendRequest(BaseModel):
    phone: str
    message: Optional[str] = ""
    message_type: Optional[str] = None
    template_name: Optional[str] = None
    template_language: Optional[str] = "ru"
    template_params: Optional[List[str]] = None
    header_image_url: Optional[str] = None

class WhatsAppBroadcastRequest(BaseModel):
    recipient_type: str = "all"
    equipment_interest_filter: Optional[str] = "all"
    client_ids: Optional[List[int]] = None
    message: Optional[str] = ""
    message_type: Optional[str] = None
    template_name: Optional[str] = None
    template_language: Optional[str] = "ru"
    template_params: Optional[List[str]] = None
    header_image_url: Optional[str] = None
    batch_limit: Optional[int] = 0
    delay_seconds: Optional[float] = 0.0
    async_mode: Optional[bool] = False

class WhatsAppChatReplyRequest(BaseModel):
    message: Optional[str] = ""
    message_type: Optional[str] = "text"
    sender_name: Optional[str] = ""
    template_name: Optional[str] = None
    template_language: Optional[str] = "ru"
    template_params: Optional[List[str]] = None
    header_image_url: Optional[str] = None

class WhatsAppSubscribeRequest(BaseModel):
    waba_id: Optional[str] = None

class UserPermissionsUpdate(BaseModel):
    permissions: Dict[str, Any]

class DealAttachPart(BaseModel):
    part_id: int
    quantity: Any = 1.0
    warehouse: Optional[str] = "main"

class DealUpdatePartQty(BaseModel):
    quantity: Any
    warehouse: Optional[str] = None

class TaskCreate(BaseModel):
    title: str
    deal_id: Optional[int] = None
    client_id: Optional[int] = None
    due_date: str
    priority: str = "normal"
    status: str = "pending"
    remind: int = 1
    notes: Optional[str] = ""
    responsible: Optional[str] = ""

# ----------------- Auth & Users -----------------

@app.post("/api/auth/login")
def login(req: LoginRequest):
    if not database.get_database_url():
        raise HTTPException(
            status_code=503,
            detail="Локальная PostgreSQL-база не подключена. Проверьте DATABASE_URL."
        )
    user = database.get_user_by_username(req.username.strip().lower())
    if not user:
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    if not database.verify_password(req.password, user["password_hash"], user["salt"]):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    if user.get("is_blocked"):
        raise HTTPException(
            status_code=403,
            detail="Ваш доступ к программе заблокирован администратором. Обратитесь к руководителю."
        )

    user_perms = database.get_user_permissions(user["id"], user["role"])
    return {
        "id": user["id"],
        "username": user["username"],
        "full_name": user["full_name"],
        "role": user["role"],
        "phone": user.get("phone") or "",
        "is_blocked": False,
        "is_protected": bool(user.get("is_protected")),
        "permissions": user_perms
    }

@app.get("/api/users")
def list_users():
    users = database.list_users()
    now = time.time()
    for u in users:
        uid = str(u.get("id"))
        uname = (u.get("username") or "").lower().strip()
        last_seen = max(online_users.get(uid, 0), online_users.get(uname, 0))
        u["is_online"] = False if u.get("is_blocked") else ((now - last_seen) <= ONLINE_TIMEOUT_SECONDS)
        u["last_seen"] = int(last_seen)
    return users

def check_effective_role(x_user_role: Any = None, role: Any = None) -> str:
    if isinstance(x_user_role, str) and x_user_role.strip():
        return x_user_role.lower().strip()
    if isinstance(role, str) and role.strip():
        return role.lower().strip()
    return ""

def check_effective_user_id(x_user_id: Any = None, user_id: Any = None) -> Optional[int]:
    for val in (x_user_id, user_id):
        if val is not None and str(val).strip().isdigit():
            return int(str(val).strip())
    return None

@app.post("/api/users")
def create_user(u: UserCreate, x_user_role: Optional[str] = Header(None, alias="X-User-Role"), role: Optional[str] = None):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Управление сотрудниками доступно исключительно Администратору")

    valid_roles = ["admin", "moderator", "manager", "sales_manager", "mechanic"]
    if u.role not in valid_roles:
        raise HTTPException(status_code=400, detail="Недопустимая роль. Доступны: admin, moderator, manager, sales_manager, mechanic")

    clean_username = u.username.strip().lower()
    if len(clean_username) < 3 or clean_username in ('undefined', 'null'):
        raise HTTPException(status_code=400, detail="Логин сотрудника должен быть не короче 3 символов")
    if len(u.password) < 4:
        raise HTTPException(status_code=400, detail="Пароль должен быть не короче 4 символов")

    try:
        return database.create_user(u.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/api/users/{user_id}")
@app.post("/api/users/{user_id}")
def update_user(user_id: int, u: UserUpdate, x_user_role: Optional[str] = Header(None, alias="X-User-Role"), role: Optional[str] = None):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Управление сотрудниками доступно исключительно Администратору")

    valid_roles = ["admin", "moderator", "manager", "sales_manager", "mechanic"]
    if u.role not in valid_roles:
        raise HTTPException(status_code=400, detail="Недопустимая роль. Доступны: admin, moderator, manager, sales_manager, mechanic")

    try:
        return database.update_user(user_id, u.model_dump())
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

class UserBlockRequest(BaseModel):
    blocked: Optional[bool] = None

@app.post("/api/users/{user_id}/block")
async def toggle_user_block(
    user_id: int,
    req: Optional[UserBlockRequest] = None,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Блокировка сотрудников доступна исключительно Администратору")

    actor_uid = check_effective_user_id(x_user_id)
    if actor_uid is not None and int(actor_uid) == int(user_id):
        raise HTTPException(status_code=400, detail="Нельзя заблокировать собственную учетную запись")

    if req is not None and req.blocked is not None:
        target_blocked = bool(req.blocked)
    else:
        target_blocked = not (await run_in_threadpool(database.is_user_blocked, user_id, True))

    try:
        result = await run_in_threadpool(database.set_user_blocked, user_id, target_blocked)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    uname = (result.get("username") or "").strip().lower()
    if target_blocked:
        online_users.pop(str(user_id), None)
        if uname:
            online_users.pop(uname, None)
        try:
            await manager.broadcast({
                "type": "user_blocked",
                "user_id": int(user_id),
                "username": uname,
                "detail": "Ваш доступ к программе заблокирован администратором",
            })
        except Exception:
            pass
    else:
        try:
            await manager.broadcast({
                "type": "user_unblocked",
                "user_id": int(user_id),
                "username": uname,
            })
        except Exception:
            pass

    return result

@app.delete("/api/users/{user_id}")
@app.post("/api/users/{user_id}/delete")
def delete_user(user_id: str, x_user_role: Optional[str] = Header(None, alias="X-User-Role"), role: Optional[str] = None):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Управление сотрудниками доступно исключительно Администратору")

    if user_id in ('undefined', 'null', '0'):
        return {"message": "Некорректный сотрудник удален"}
    try:
        numeric_id = int(user_id)
        return database.delete_user(numeric_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

# ----------------- Settings & Branding & Backup -----------------

@app.get("/api/settings")
def get_settings():
    return database.get_settings()

@app.post("/api/settings")
def update_settings(s: FullSettingsUpdate):
    update_data = s.model_dump(exclude_unset=True)
    return database.update_settings(update_data)

@app.get("/api/settings/stats")
def get_system_stats():
    return database.get_system_stats()

@app.get("/api/settings/backup")
def download_database_backup():
    try:
        dump = database.dump_postgres_sql()
        filename = f"specmash_crm_postgres_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sql"
        return Response(
            content=dump,
            media_type="application/sql",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка создания SQL-бэкапа: {str(e)}")


@app.post("/api/settings/backup/restore")
async def restore_database_backup(file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith(".sql"):
        raise HTTPException(status_code=400, detail="Загрузите файл PostgreSQL .sql")
    try:
        content = await file.read()
        dump = content.decode("utf-8-sig")
        result = database.restore_postgres_sql(dump)
        return {"message": "PostgreSQL-база успешно восстановлена", **result}
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="SQL-бэкап должен быть в кодировке UTF-8")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка восстановления SQL-бэкапа: {str(e)}")

@app.get("/api/backup/json")
def export_json_backup():
    """Exports full database state as JSON."""
    try:
        data = database.dump_all_data()
        data["exported_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        data["app"] = "СТО Спецмаш CRM"
        data["version"] = "2.0.0"
        return data
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка экспорта базы: {str(e)}")

@app.post("/api/backup/restore")
async def restore_json_backup(req: Dict[str, Any]):
    """Restores full database state from JSON."""
    try:
        counts = database.restore_all_data(req)
        return {
            "message": "База данных успешно восстановлена",
            "restored_counts": counts
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка восстановления базы: {str(e)}")

@app.post("/api/sync/hydrate")
def sync_hydrate_records(payload: Dict[str, Any]):
    """Syncs client records to PostgreSQL."""
    try:
        counts = database.restore_all_data(payload)
        return {"status": "ok", "synced": counts}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/api/settings/logo")
async def upload_logo(file: UploadFile = File(...)):
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in [".png", ".jpg", ".jpeg", ".svg", ".webp"]:
        raise HTTPException(status_code=400, detail="Поддерживаются только форматы PNG, JPG, JPEG, SVG, WebP")

    contents = await file.read()
    if len(contents) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Размер логотипа не должен превышать 5 МБ")
    mime_types = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".svg": "image/svg+xml", ".webp": "image/webp"
    }
    mime = mime_types.get(ext, "image/png")
    old_logo = database.get_settings().get("logo_url", "")
    if old_logo.startswith("/static/uploads/"):
        old_path = os.path.join(UPLOADS_DIR, os.path.basename(old_logo.split("?", 1)[0]))
        if os.path.isfile(old_path):
            os.remove(old_path)

    filename = f"logo-{uuid.uuid4().hex}{ext}"
    logo_path = os.path.join(UPLOADS_DIR, filename)
    with open(logo_path, "wb") as logo_file:
        logo_file.write(contents)
    logo_url = f"/static/uploads/{filename}"

    database.update_settings({"logo_url": logo_url})
    return {"logo_url": logo_url, "message": "Логотип успешно обновлен"}

@app.delete("/api/settings/logo")
def delete_logo():
    old_logo = database.get_settings().get("logo_url", "")
    if old_logo.startswith("/static/uploads/"):
        old_path = os.path.join(UPLOADS_DIR, os.path.basename(old_logo.split("?", 1)[0]))
        if os.path.isfile(old_path):
            os.remove(old_path)
    database.update_settings({"logo_url": ""})
    return {"message": "Логотип сброшен к стандартному"}

@app.get("/favicon.ico", include_in_schema=False)
@app.get("/api/settings/favicon", include_in_schema=False)
def serve_favicon():
    """Serves the login screen logo (auth_logo_url) as the application favicon."""
    try:
        settings = database.get_settings()
    except Exception:
        settings = {}

    fav_src = (settings.get("auth_logo_url") or "").strip() or (settings.get("logo_url") or "").strip()

    if fav_src.startswith("data:"):
        try:
            header, _, b64_data = fav_src.partition(",")
            mime = header.split(";")[0][5:] or "image/png"
            raw_bytes = base64.b64decode(b64_data)
            return Response(content=raw_bytes, media_type=mime, headers={"Cache-Control": "no-cache"})
        except Exception:
            pass
    elif fav_src.startswith("/static/"):
        rel_path = fav_src[len("/static/"):].split("?", 1)[0]
        full_path = os.path.normpath(os.path.join(STATIC_DIR, rel_path))
        if full_path.startswith(os.path.normpath(STATIC_DIR)) and os.path.isfile(full_path):
            return FileResponse(full_path, headers={"Cache-Control": "no-cache"})
    elif fav_src.startswith(("http://", "https://")):
        return RedirectResponse(fav_src)

    default_logo = os.path.join(UPLOADS_DIR, "logo.png")
    if os.path.isfile(default_logo):
        return FileResponse(default_logo, headers={"Cache-Control": "no-cache"})

    fallback_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect width="64" height="64" rx="14" fill="#2563eb"/>'
        '<path d="M42.7 21.3a10 10 0 0 0-13.4 13.4L16 48l4 4 13.3-13.3a10 10 0 0 0 13.4-13.4l-5.7 5.7-4-4 5.7-5.7z" fill="#fff"/>'
        '</svg>'
    )
    return Response(content=fallback_svg, media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})

# ----------------- Dashboard & Analytics -----------------

@app.get("/api/dashboard")
@app.get("/api/dashboard/metrics")
def get_dashboard(year: Optional[str] = None, month: Optional[str] = None):
    return database.get_dashboard_metrics(year=year, month=month)

# ----------------- Clients -----------------

@app.get("/api/clients")
def list_clients(q: Optional[str] = None):
    return database.list_clients(q=q)

@app.post("/api/clients")
def create_client(client: ClientCreate):
    return database.create_client(client.model_dump())

@app.post("/api/clients/merge")
def merge_clients_endpoint(req: ClientMergeRequest):
    try:
        return database.merge_clients(req.source_client_id, req.target_client_id, req.merged_data)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/clients/{client_id}")
def get_client(client_id: int):
    try:
        return database.get_crm_client(client_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Клиент не найден")

@app.put("/api/clients/{client_id}")
@app.post("/api/clients/{client_id}")
def update_client(client_id: int, client: ClientCreate):
    return database.update_client(client_id, client.model_dump())

@app.delete("/api/clients/{client_id}")
@app.post("/api/clients/{client_id}/delete")
def delete_client(
    client_id: int,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role != "admin":
        raise HTTPException(
            status_code=403,
            detail="Удаление сохраненных клиентов разрешено только Администратору"
        )
    return database.delete_client(client_id)

# ----------------- Equipment (База техники) -----------------

@app.get("/api/equipment")
def list_equipment(q: Optional[str] = None, category: Optional[str] = None):
    return database.list_equipment(q=q, category=category)

@app.post("/api/equipment")
def create_equipment(eq: EquipmentCreate):
    return database.create_equipment(eq.model_dump())

@app.get("/api/equipment/{eq_id}")
def get_equipment_detail(eq_id: int):
    try:
        return database.get_equipment(eq_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Техника не найдена")

@app.put("/api/equipment/{eq_id}")
@app.post("/api/equipment/{eq_id}")
def update_equipment(eq_id: int, eq: EquipmentCreate):
    return database.update_equipment(eq_id, eq.model_dump())

@app.delete("/api/equipment/{eq_id}")
@app.post("/api/equipment/{eq_id}/delete")
def delete_equipment(eq_id: int):
    return database.delete_equipment(eq_id)

# ----------------- Sales Equipment Catalog (База техники для продажи) -----------------

@app.get("/api/sales-equipment")
def list_sales_equipment(q: Optional[str] = None, category: Optional[str] = None):
    return database.list_sales_equipment(q=q, category=category)

@app.post("/api/sales-equipment")
def create_sales_equipment(item: SalesEquipmentCreate):
    if not item.name or not item.name.strip():
        raise HTTPException(status_code=400, detail="Укажите наименование / модель техники")
    return database.create_sales_equipment(item.model_dump())

@app.get("/api/sales-equipment/{item_id}")
def get_sales_equipment_detail(item_id: int):
    try:
        return database.get_sales_equipment(item_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Модель техники не найдена")

@app.put("/api/sales-equipment/{item_id}")
@app.post("/api/sales-equipment/{item_id}")
def update_sales_equipment(item_id: int, item: SalesEquipmentCreate):
    return database.update_sales_equipment(item_id, item.model_dump())

@app.delete("/api/sales-equipment/{item_id}")
@app.post("/api/sales-equipment/{item_id}/delete")
def delete_sales_equipment(item_id: int):
    return database.delete_sales_equipment(item_id)

# ----------------- Deals / Kanban & List Pipeline -----------------

@app.get("/api/deals")
def list_deals(stage: Optional[str] = None, q: Optional[str] = None, deal_type: Optional[str] = None):
    try:
        database.sync_sales_overdue_reminders()
    except Exception:
        pass
    return database.list_deals(stage=stage, q=q, deal_type=deal_type)

@app.post("/api/deals")
async def create_deal(deal: DealCreate):
    res = await run_in_threadpool(database.create_deal, deal.model_dump())
    if deal.deal_type == "sales":
        database._sales_reminder_sync_ts = 0.0
    # Broadcast to all connected WebSockets
    await manager.broadcast({
        "type": "deal_created",
        "deal": res
    })
    return res

@app.get("/api/deals/{deal_id}")
def get_deal(deal_id: int):
    try:
        return database.get_deal(deal_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Сделка не найдена")

@app.patch("/api/deals/{deal_id}/stage")
@app.post("/api/deals/{deal_id}/stage")
@app.put("/api/deals/{deal_id}/stage")
async def update_deal_stage(
    deal_id: int,
    update: DealStageUpdate,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    try:
        existing = await run_in_threadpool(database.get_deal, deal_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Сделка не найдена")

    # Requirement #5: Forbid changes to closed/paid deals for non-admins
    if existing.get("stage") in ("completed", "paid", "issued", "closed") and effective_role != "admin":
        raise HTTPException(
            status_code=403,
            detail="Изменение стадии закрытых/оплаченных сделок разрешено только Администратору"
        )

    res = await run_in_threadpool(database.update_deal_stage, deal_id, update.stage, update.closing_outcome)
    if existing.get("deal_type") == "sales":
        database._sales_reminder_sync_ts = 0.0
    await manager.broadcast({
        "type": "deal_stage_updated",
        "deal_id": deal_id,
        "stage": update.stage,
        "data": res
    })
    return res

@app.put("/api/deals/{deal_id}")
@app.post("/api/deals/{deal_id}")
async def update_deal(
    deal_id: int,
    deal: DealCreate,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    effective_uid = check_effective_user_id(x_user_id)
    try:
        existing = await run_in_threadpool(database.get_deal, deal_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Сделка не найдена")

    # Requirement #5: Forbid changes to closed/paid deals unless admin or granted can_edit_closed_deals
    if existing.get("stage") in ("completed", "paid", "issued", "closed") and not (await run_in_threadpool(database.user_has_permission, effective_uid, effective_role, "can_edit_closed_deals")):
        raise HTTPException(
            status_code=403,
            detail="Редактирование закрытых/оплаченных сделок разрешено только Администратору"
        )

    res = await run_in_threadpool(database.update_deal, deal_id, deal.model_dump())
    if deal.deal_type == "sales" or existing.get("deal_type") == "sales":
        database._sales_reminder_sync_ts = 0.0
    await manager.broadcast({
        "type": "deal_updated",
        "deal_id": deal_id,
        "deal": res
    })
    return res

@app.delete("/api/deals/{deal_id}")
@app.post("/api/deals/{deal_id}/delete")
async def delete_deal(
    deal_id: int,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    effective_uid = check_effective_user_id(x_user_id)
    try:
        deal = await run_in_threadpool(database.get_deal, deal_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Сделка не найдена")

    # Requirement #1: Only admin (or user with can_delete_deals) can delete completed deals
    if deal.get("stage") == "completed" and not (await run_in_threadpool(database.user_has_permission, effective_uid, effective_role, "can_delete_deals")):
        raise HTTPException(
            status_code=403,
            detail="Удаление закрытых сделок (стадии 'Оплачено' / 'Выдано') разрешено только Администратору"
        )

    res = await run_in_threadpool(database.delete_deal, deal_id)
    await manager.broadcast({
        "type": "deal_deleted",
        "deal_id": deal_id
    })
    return res

@app.post("/api/deals/{deal_id}/parts")
async def attach_part_to_deal(
    deal_id: int,
    item: DealAttachPart,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    try:
        existing = await run_in_threadpool(database.get_deal, deal_id)
        if existing.get("stage") in ("completed", "paid", "issued", "closed") and effective_role != "admin":
            raise HTTPException(status_code=403, detail="Добавление запчастей в закрытые/оплаченные сделки разрешено только Администратору")
    except KeyError:
        raise HTTPException(status_code=404, detail="Сделка не найдена")
    try:
        res = await run_in_threadpool(database.attach_part_to_deal, deal_id, item.part_id, item.quantity, item.warehouse)
        await manager.broadcast({
            "type": "deal_parts_updated",
            "deal_id": deal_id,
            "data": res
        })
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.patch("/api/deals/{deal_id}/parts/{deal_part_id}")
@app.put("/api/deals/{deal_id}/parts/{deal_part_id}")
@app.post("/api/deals/{deal_id}/parts/{deal_part_id}/quantity")
async def update_deal_part_quantity(
    deal_id: int,
    deal_part_id: int,
    item: DealUpdatePartQty,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    try:
        existing = await run_in_threadpool(database.get_deal, deal_id)
        if existing.get("stage") in ("completed", "paid", "issued", "closed") and effective_role != "admin":
            raise HTTPException(status_code=403, detail="Изменение запчастей в закрытых/оплаченных сделках разрешено только Администратору")
    except KeyError:
        raise HTTPException(status_code=404, detail="Сделка не найдена")
    try:
        res = await run_in_threadpool(database.update_deal_part_quantity, deal_id, deal_part_id, item.quantity, item.warehouse)
        await manager.broadcast({
            "type": "deal_parts_updated",
            "deal_id": deal_id,
            "data": res
        })
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/deals/{deal_id}/parts/{deal_part_id}")
@app.post("/api/deals/{deal_id}/parts/{deal_part_id}/delete")
@app.post("/api/deals/{deal_id}/parts/{deal_part_id}")
async def remove_part_from_deal(
    deal_id: int,
    deal_part_id: int,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    try:
        existing = await run_in_threadpool(database.get_deal, deal_id)
        if existing.get("stage") in ("completed", "paid", "issued", "closed") and effective_role != "admin":
            raise HTTPException(status_code=403, detail="Удаление запчастей из закрытых/оплаченных сделок разрешено только Администратору")
    except KeyError:
        raise HTTPException(status_code=404, detail="Сделка не найдена")
    try:
        res = await run_in_threadpool(database.remove_part_from_deal, deal_id, deal_part_id)
        await manager.broadcast({
            "type": "deal_parts_updated",
            "deal_id": deal_id,
            "data": res
        })
        return res
    except KeyError:
        return {"message": "Запчасть уже удалена"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ----------------- Warehouse / Spare Parts -----------------

@app.get("/api/parts")
def list_parts(q: Optional[str] = None, low_stock: bool = False, category: Optional[str] = None):
    return database.list_parts(q=q, low_stock=low_stock, category=category)

@app.get("/api/parts/{part_id}/history")
def get_part_history_endpoint(part_id: int):
    try:
        return database.get_part_sales_history(part_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Запчасть не найдена")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка загрузки истории запчасти: {str(e)}")

@app.post("/api/parts")
def create_part(part: PartCreate):
    try:
        return database.create_part(part.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка сохранения запчасти: {str(e)}")

@app.put("/api/parts/{part_id}")
@app.post("/api/parts/{part_id}")
def update_part(part_id: int, part: PartCreate):
    return database.update_part(part_id, part.model_dump())

@app.post("/api/parts/{part_id}/stock")
def adjust_part_stock(part_id: int, adjust: PartStockAdjust):
    try:
        return database.adjust_part_stock(
            part_id,
            adjust.quantity_change,
            adjust.comment or "Корректировка остатка",
            warehouse=adjust.warehouse or "main",
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Запчасть не найдена")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/stock/movements")
def get_stock_movements(limit: int = 50):
    return database.get_stock_movements(limit=limit)

@app.delete("/api/parts/{part_id}")
@app.post("/api/parts/{part_id}/delete")
def delete_part(part_id: int):
    return database.delete_part(part_id)

# ----------------- Tasks & Planner -----------------

@app.get("/api/tasks")
def list_tasks(status: Optional[str] = None):
    return database.list_tasks(status=status)

@app.post("/api/tasks")
def create_task(task: TaskCreate):
    return database.create_task(task.model_dump())

@app.put("/api/tasks/{task_id}")
@app.post("/api/tasks/{task_id}")
def update_task_endpoint(
    task_id: int,
    task: TaskUpdate,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    effective_uid = check_effective_user_id(x_user_id)
    if not database.user_has_permission(effective_uid, effective_role, "can_edit_tasks"):
        raise HTTPException(status_code=403, detail="Редактирование задач разрешено только Администратору")
    try:
        return database.update_task(task_id, task.model_dump(exclude_unset=True))
    except KeyError:
        raise HTTPException(status_code=404, detail="Задача не найдена")

@app.patch("/api/tasks/{task_id}/toggle")
@app.post("/api/tasks/{task_id}/toggle")
def toggle_task(task_id: int):
    try:
        return database.toggle_task(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Задача не найдена")

@app.delete("/api/tasks/{task_id}")
@app.post("/api/tasks/{task_id}/delete")
def delete_task(task_id: int):
    return database.delete_task(task_id)

# ----------------- Export / Import -----------------

ROLE_LABELS = {
    'admin': 'Администратор',
    'moderator': 'Модератор',
    'manager': 'Менеджер (допуск Механика)',
    'mechanic': 'Мастер-механик'
}

STAGE_LABELS = {
    'new': 'Новая заявка / Запрос',
    'diagnostic': 'Диагностика',
    'estimate': 'Подбор / Согласование сметы',
    'in_progress': 'В работе / Ремонт',
    'parts_waiting': 'Ожидание запчастей',
    'ready': 'Готово к выдаче / Скомплектовано',
    'completed': 'Оплачено и выдано',
    'cancelled': 'Отказ / Архив'
}

def generate_table_xlsx(table: str) -> bytes:
    if not openpyxl:
        raise HTTPException(status_code=500, detail="Модуль openpyxl не установлен на сервере")

    wb = openpyxl.Workbook()
    ws = wb.active
    header_fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    header_align = Alignment(horizontal='center', vertical='center', wrap_text=True)
    thin_border = Border(
        left=Side(style='thin', color='CBD5E1'), right=Side(style='thin', color='CBD5E1'),
        top=Side(style='thin', color='CBD5E1'), bottom=Side(style='thin', color='CBD5E1')
    )

    headers = []
    rows_data = []

    if table == 'clients':
        ws.title = 'База клиентов'
        headers = ['ID', 'ФИО / Контактное лицо', 'Компания', 'Телефон', 'Email', 'ИНН', 'Банк', 'Расчетный счет', 'Фактический адрес', 'Заметки', 'Дата регистрации']
        for c in database.list_clients():
            rows_data.append([
                c.get('id'), c.get('name', ''), c.get('company', ''), c.get('phone', ''),
                c.get('email', ''), c.get('inn', ''), c.get('bank_name', ''), c.get('bank_account', ''),
                c.get('address', ''), c.get('notes', ''), c.get('created_at', '')
            ])
    elif table == 'equipment':
        ws.title = 'База техники'
        headers = ['ID', 'Марка и модель техники', 'Категория', 'VIN / Серийный №', 'Год выпуска', 'Наработка', 'Статус', 'Владелец (Клиент)', 'Примечания', 'Дата добавления']
        for eq in database.list_equipment():
            rows_data.append([
                eq.get('id'), eq.get('name', ''), eq.get('category', ''), eq.get('serial_vin', ''),
                eq.get('year') or '', eq.get('operating_hours', ''), eq.get('status', ''),
                eq.get('client_name', ''), eq.get('notes', ''), eq.get('created_at', '')
            ])
    elif table == 'parts':
        ws.title = 'Склад запчастей'
        headers = ['ID', 'Артикул (SKU)', 'Наименование запчасти', 'Категория', 'Остаток на складе', 'Мин. порог', 'Себестоимость (AMD)', 'Розничная цена (AMD)', 'Место хранения']
        for p in database.list_parts():
            rows_data.append([
                p.get('id'), p.get('sku', ''), p.get('name', ''), p.get('category', ''),
                p.get('quantity', 0), p.get('min_threshold', 2),
                float(p.get('purchase_price') or 0.0), float(p.get('selling_price') or 0.0),
                p.get('location', '')
            ])
    elif table == 'deals':
        ws.title = 'Заказ-наряды и продажи'
        headers = [
            'ID', 'Тип сделки', 'Тема наряда / Заказ', 'Клиент / Заказчик', 'Техника заказчика', 'VIN номер',
            'Стадия воронки', 'Приоритет', 'Ответственный', 'Кол-во отв.',
            'Сумма (AMD)', 'Доля выручки на 1 отв. (AMD)', 'Себестоимость (AMD)',
            'Прибыль (AMD)', 'Доля прибыли на 1 отв. (AMD)',
            'Срок (Дедлайн)', 'Дата создания', 'Дата завершения'
        ]
        for d in database.list_deals():
            stage_ru = STAGE_LABELS.get(d.get('stage'), d.get('stage', ''))
            amt = float(d.get('amount') or 0.0)
            cst = float(d.get('cost') or 0.0)
            profit = amt - cst
            resp_raw = str(d.get('responsible') or '').strip()
            resp_unique = []
            seen_resp = set()
            for r_item in resp_raw.split(','):
                r_clean = r_item.strip()
                if r_clean and r_clean.lower() not in seen_resp:
                    seen_resp.add(r_clean.lower())
                    resp_unique.append(r_clean)
            resp_count = max(len(resp_unique), 1)
            amt_share = round(amt / resp_count, 2)
            profit_share = round(profit / resp_count, 2)
            dtype = d.get('deal_type')
            if dtype == 'parts_sale':
                type_ru = "Продажа запчастей"
            elif dtype == 'sales':
                type_ru = "Отдел продаж спецтехники"
            else:
                type_ru = "Заказ-наряд СТО"
            rows_data.append([
                d.get('id'), type_ru, d.get('title', ''), d.get('client_name', ''), d.get('equipment_name', ''),
                d.get('equipment_vin', ''), stage_ru, d.get('priority', 'normal'), resp_raw, len(resp_unique) or 1,
                amt, amt_share, cst, profit, profit_share,
                d.get('deadline') or '', d.get('created_at', ''), d.get('completed_at') or ''
            ])
    elif table == 'users':
        ws.title = 'Сотрудники СТО'
        headers = ['ID', 'ФИО сотрудника', 'Логин', 'Роль в системе', 'Телефон', 'Дата регистрации']
        for u in database.list_users():
            role_ru = ROLE_LABELS.get(u.get('role'), u.get('role', ''))
            rows_data.append([
                u.get('id'), u.get('full_name', ''), u.get('username', ''),
                role_ru, u.get('phone', ''), u.get('created_at', '')
            ])
    elif table == 'tasks':
        ws.title = 'Задачи и напоминания'
        headers = ['ID', 'Название задачи', 'Ответственный', 'Срок выполнения', 'Приоритет', 'Статус', 'Клиент', 'Наряд', 'Заметки', 'Дата создания']
        for t in database.list_tasks():
            status_ru = 'Выполнено' if t.get('status') == 'completed' else 'В ожидании'
            rows_data.append([
                t.get('id'), t.get('title', ''), t.get('responsible', ''),
                t.get('due_date', ''), t.get('priority', 'normal'),
                status_ru, t.get('client_name', ''), t.get('deal_title', ''),
                t.get('notes', ''), t.get('created_at', '')
            ])
    else:
        raise HTTPException(status_code=400, detail="Неверная таблица для экспорта")

    ws.append(headers)
    ws.row_dimensions[1].height = 28
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_align
        cell.border = thin_border

    for row_idx, r in enumerate(rows_data, 2):
        ws.append(r)
        ws.row_dimensions[row_idx].height = 20
        for cell in ws[row_idx]:
            cell.border = thin_border
            cell.alignment = Alignment(vertical='center')

    for col in ws.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = get_column_letter(col[0].column)
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 45)

    # Second worksheet with per-employee financial summary (with equal revenue/cost split among multiple responsibles)
    if table == 'deals':
        ws_emp = wb.create_sheet(title='Выручка по сотрудникам')
        emp_headers = [
            'Сотрудник', 'Закрыто нарядов / сделок', 'В работе',
            'Выручка (AMD)', 'Выручка (USD)', 'Выручка (EUR)',
            'Себестоимость (AMD)',
            'Чистая прибыль (AMD)', 'Прибыль (USD)', 'Прибыль (EUR)',
            'Средний чек (AMD)', 'Средний чек (USD)', 'Средний чек (EUR)'
        ]
        ws_emp.append(emp_headers)
        ws_emp.row_dimensions[1].height = 28
        for cell in ws_emp[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = header_align
            cell.border = thin_border
        metrics = database.get_dashboard_metrics()
        for idx_emp, emp in enumerate(metrics.get('mechanics_revenue', []), 2):
            rbc = emp.get('revenue_by_currency') or {}
            cbc = emp.get('cost_by_currency') or {}
            pbc = emp.get('profit_by_currency') or {}
            abc = emp.get('avg_deal_by_currency') or {}
            ws_emp.append([
                emp.get('name', ''),
                emp.get('completed_deals_count', 0),
                emp.get('active_deals_count', 0),
                float(rbc.get('AMD') or 0.0),
                float(rbc.get('USD') or 0.0),
                float(rbc.get('EUR') or 0.0),
                float(cbc.get('AMD') or 0.0),
                float(pbc.get('AMD') or 0.0),
                float(pbc.get('USD') or 0.0),
                float(pbc.get('EUR') or 0.0),
                float(abc.get('AMD') or 0.0),
                float(abc.get('USD') or 0.0),
                float(abc.get('EUR') or 0.0),
            ])
            ws_emp.row_dimensions[idx_emp].height = 20
            for cell in ws_emp[idx_emp]:
                cell.border = thin_border
                cell.alignment = Alignment(vertical='center')
        for col in ws_emp.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            col_letter = get_column_letter(col[0].column)
            ws_emp.column_dimensions[col_letter].width = min(max(max_len + 4, 14), 45)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

@app.get("/api/export/{table}/xlsx")
def export_table_xlsx(table: str, x_user_role: Optional[str] = Header(None, alias="X-User-Role"), role: Optional[str] = None):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role in ("mechanic", "manager"):
        raise HTTPException(status_code=403, detail="Доступ к разделу 'Импорт & Экспорт' запрещен для роли Механик/Менеджер")

    xlsx_bytes = generate_table_xlsx(table)
    filename = f"specmash_{table}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response = Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response

@app.get("/api/export/{table}")
def export_table(table: str, format: str = "xlsx", x_user_role: Optional[str] = Header(None, alias="X-User-Role"), role: Optional[str] = None):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role in ("mechanic", "manager"):
        raise HTTPException(status_code=403, detail="Доступ к разделу 'Импорт & Экспорт' запрещен для роли Механик/Менеджер")

    if format == "xlsx":
        return export_table_xlsx(table, x_user_role, role)

    valid_tables = ["clients", "equipment", "parts", "deals", "tasks", "users"]
    if table not in valid_tables:
        raise HTTPException(status_code=400, detail="Неверная таблица для экспорта")

    with database.get_database_client() as client:
        r = client.get(f"/{table}", params={"select": "*"})
        rows = r.json() if r.status_code == 200 else []

    if not rows:
        return Response(content="Таблица пуста", media_type="text/csv")

    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output, delimiter=';')
    headers = list(rows[0].keys())
    writer.writerow(headers)
    for row in rows:
        writer.writerow([row.get(col, '') for col in headers])

    filename = f"export_{table}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    response = Response(content=output.getvalue().encode('utf-8-sig'), media_type="text/csv")
    response.headers["Content-Disposition"] = f"attachment; filename={filename}"
    return response

@app.post("/api/import/clients")
async def import_clients(file: UploadFile = File(...), x_user_role: Optional[str] = Header(None, alias="X-User-Role"), role: Optional[str] = None):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role in ("mechanic", "manager"):
        raise HTTPException(status_code=403, detail="Доступ к импорту запрещен для роли Механик/Менеджер")

    content = await file.read()
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = content.decode('cp1251')

    reader = csv.DictReader(io.StringIO(text), delimiter=';' if ';' in text else ',')
    imported_count = 0

    for row in reader:
        name = row.get("name") or row.get("ФИО") or row.get("Имя")
        if not name:
            continue
        try:
            database.create_client({
                "name": name.strip(),
                "company": (row.get("company") or row.get("Компания") or "").strip(),
                "phone": (row.get("phone") or row.get("Телефон") or "+37499000000").strip(),
                "email": (row.get("email") or row.get("Email") or "").strip(),
                "address": (row.get("address") or row.get("Адрес") or "").strip(),
                "notes": (row.get("notes") or row.get("Заметки") or "Импортировано из CSV").strip(),
                "inn": (row.get("inn") or row.get("ИНН") or "").strip(),
                "bank_name": (row.get("bank_name") or row.get("Банк") or "").strip(),
                "bank_account": (row.get("bank_account") or row.get("Счет") or "").strip(),
            })
            imported_count += 1
        except Exception:
            pass

    return {"imported": imported_count, "message": f"Успешно импортировано {imported_count} клиентов"}

@app.post("/api/import/parts")
async def import_parts(file: UploadFile = File(...), x_user_role: Optional[str] = Header(None, alias="X-User-Role"), role: Optional[str] = None):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role in ("mechanic", "manager"):
        raise HTTPException(status_code=403, detail="Доступ к импорту запрещен для роли Механик/Менеджер")

    content = await file.read()
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = content.decode('cp1251')

    reader = csv.DictReader(io.StringIO(text), delimiter=';' if ';' in text else ',')
    imported_count = 0

    for row in reader:
        sku = row.get("sku") or row.get("Артикул")
        name = row.get("name") or row.get("Наименование")
        if not sku or not name:
            continue
        try:
            database.create_part({
                "sku": sku.strip(),
                "name": name.strip(),
                "category": (row.get("category") or row.get("Категория") or "Общее").strip(),
                "quantity": int(row.get("quantity") or row.get("Количество") or 0),
                "purchase_price": float(row.get("purchase_price") or row.get("Закупка") or 0.0),
                "selling_price": float(row.get("selling_price") or row.get("Продажа") or 0.0),
                "location": (row.get("location") or row.get("Склад") or "").strip(),
                "min_threshold": int(row.get("min_threshold") or 2)
            })
            imported_count += 1
        except Exception:
            pass

    return {"imported": imported_count, "message": f"Успешно импортировано {imported_count} запчастей"}

# ----------------- Static Frontend -----------------

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/")
def serve_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        return FileResponse(index_file)
    return {"status": "СТО Спецмаш CRM Server running."}

@app.get("/privacy")
@app.get("/privacy/")
def serve_privacy():
    privacy_file = os.path.join(STATIC_DIR, "privacy.html")
    if os.path.exists(privacy_file):
        return FileResponse(privacy_file, media_type="text/html; charset=utf-8")
    raise HTTPException(status_code=404, detail="Privacy policy page not found")

if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("server:app", host=host, port=port, reload=True)


# ----------------- v1.2.3 Endpoints: Top Parts, Equipment History, Permissions, WhatsApp -----------------

@app.get("/api/dashboard/top-parts")
def get_top_parts(limit: int = 10, year: Optional[str] = None, month: Optional[str] = None):
    return database.get_top_sold_parts(limit=limit, year=year, month=month)

@app.get("/api/dashboard/top-sales-equipment")
def get_top_sales_equipment(
    limit: int = 10,
    category: Optional[str] = "all",
    year: Optional[str] = None,
    month: Optional[str] = None,
):
    return database.get_top_sold_sales_equipment(limit=limit, category=category, year=year, month=month)

@app.get("/api/equipment/{eq_id}/history")
def get_equipment_history_endpoint(eq_id: int):
    return database.get_equipment_history(eq_id)

@app.get("/api/users/{user_id}/permissions")
def get_user_permissions_endpoint(user_id: int):
    user = next((u for u in database.list_users() if u.get("id") == user_id), None)
    role = user.get("role", "mechanic") if user else "mechanic"
    return database.get_user_permissions(user_id, role)

@app.post("/api/users/{user_id}/permissions")
def save_user_permissions_endpoint(
    user_id: int,
    req: UserPermissionsUpdate,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role != "admin":
        raise HTTPException(status_code=403, detail="Настройка прав доступа разрешена только Администратору")
    return database.save_user_permissions(user_id, req.permissions)

@app.get("/api/marketing/whatsapp/config")
def get_whatsapp_config_endpoint(
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Настройки WhatsApp API доступны только Администратору")
    s = database.get_settings()
    token = s.get("whatsapp_access_token") or ""
    masked_token = (token[:6] + "..." + token[-4:]) if len(token) > 12 else token
    return {
        "phone_number_id": s.get("whatsapp_phone_number_id") or "",
        "waba_id": s.get("whatsapp_waba_id") or "",
        "access_token": masked_token,
        "has_token": bool(token and token != "EAAGdummyTokenTest"),
        "sender_name": s.get("whatsapp_sender_name") or "СТО Спецмаш",
        "verify_token": database.get_whatsapp_verify_token(),
        "webhook_path": "/api/marketing/whatsapp/webhook",
        "api_version": database.WHATSAPP_GRAPH_API_VERSION,
    }

@app.post("/api/marketing/whatsapp/config")
def update_whatsapp_config_endpoint(
    cfg: WhatsAppConfigUpdate,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role != "admin":
        raise HTTPException(status_code=403, detail="Настройка WhatsApp API разрешена только Администратору")
    phone_id = (cfg.whatsapp_phone_number_id or cfg.phone_number_id or "").strip()
    waba = (cfg.whatsapp_waba_id or cfg.waba_id or "").strip()
    tok = (cfg.whatsapp_access_token or cfg.access_token or "").strip()
    sender = (cfg.whatsapp_sender_name or cfg.sender_name or "").strip()
    verify_tok = (cfg.whatsapp_verify_token or cfg.verify_token or "").strip()

    database.save_setting("whatsapp_phone_number_id", phone_id)
    database.save_setting("whatsapp_waba_id", waba)
    if tok and "..." not in tok:
        database.save_setting("whatsapp_access_token", tok)
    if sender:
        database.save_setting("whatsapp_sender_name", sender)
    if verify_tok:
        database.save_setting("whatsapp_verify_token", verify_tok)
    return {"success": True, "message": "Настройки WhatsApp успешно сохранены"}

@app.post("/api/marketing/whatsapp/test-connection")
def test_whatsapp_connection_endpoint(
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    return database.test_whatsapp_connection()

@app.post("/api/marketing/whatsapp/subscribe-app")
def subscribe_whatsapp_app_endpoint(
    req: Optional[WhatsAppSubscribeRequest] = None,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Подписка WABA на приложение разрешена только Администратору")
    waba_id = (req.waba_id or "").strip() if req else ""
    return database.subscribe_whatsapp_waba_app(waba_id=waba_id or None)

@app.get("/api/marketing/whatsapp/subscribed-apps")
def get_whatsapp_subscribed_apps_endpoint(
    waba_id: Optional[str] = None,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Проверка подписки WABA доступна только Администратору")
    return database.get_whatsapp_subscribed_apps(waba_id=(waba_id or "").strip() or None)

@app.get("/api/marketing/whatsapp/webhook-logs")
def get_whatsapp_webhook_logs_endpoint(
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Лог Webhook доступен только Администратору")
    return database.get_whatsapp_webhook_logs()

def _personalize_wa_text(raw: str, client_name: str, company: str) -> str:
    return (
        str(raw or "")
        .replace("{Имя}", client_name)
        .replace("{Компания}", company)
        .replace("{СТО}", "СТО Спецмаш")
    )

@app.post("/api/marketing/whatsapp/upload-header-image")
async def upload_whatsapp_header_image(
    request: Request,
    file: UploadFile = File(...),
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Загрузка изображений для шаблонов доступна только Администратору")

    orig_name = os.path.basename(file.filename or "image.jpg")
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise HTTPException(status_code=400, detail="Поддерживаются только изображения JPG, PNG или WEBP")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Пустой файл изображения")
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Размер изображения не должен превышать 5 МБ (лимит WhatsApp)")

    fname = f"wa_header_{int(time.time())}_{uuid.uuid4().hex[:8]}{ext}"
    save_path = os.path.join(UPLOADS_DIR, fname)
    with open(save_path, "wb") as f:
        f.write(content)

    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    rel_url = f"/static/uploads/{fname}"
    full_url = f"{proto}://{host}{rel_url}" if host else rel_url
    return {"success": True, "url": full_url, "path": rel_url, "filename": fname}

@app.post("/api/marketing/whatsapp/send")
def send_whatsapp_single(
    req: WhatsAppSendRequest,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    eff_params = None
    if isinstance(req.template_params, list):
        eff_params = [_personalize_wa_text(p, "Тестовый клиент", "СТО Спецмаш") for p in req.template_params if str(p or "").strip()]
    eff_msg = _personalize_wa_text(req.message or "", "Тестовый клиент", "СТО Спецмаш")
    return database.send_whatsapp_message(
        to_phone=req.phone,
        message_text=eff_msg,
        template_name=req.template_name,
        template_language=req.template_language or "ru",
        template_params=eff_params,
        message_type=req.message_type,
        header_image_url=req.header_image_url,
    )

_wa_broadcast_lock = threading.Lock()
_wa_broadcast_cancel_event = threading.Event()
_wa_broadcast_job: Dict[str, Any] = {
    "status": "idle",
    "job_id": "",
    "recipient_type": "",
    "message_type": "",
    "template_name": "",
    "total_matched": 0,
    "batch_size": 0,
    "processed": 0,
    "accepted_count": 0,
    "failed_count": 0,
    "delay_seconds": 3.0,
    "current_phone": "",
    "started_at": "",
    "finished_at": "",
}

def _run_wa_broadcast_batch(
    targets: List[Dict[str, Any]],
    req: WhatsAppBroadcastRequest,
    eff_type: str,
    delay_seconds: float,
    cancel_event: Optional[threading.Event] = None,
    job_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    total_batch = len(targets)
    for idx, c in enumerate(targets):
        if cancel_event is not None and cancel_event.is_set():
            break
        phone = c.get("phone")
        client_name = c.get("name") or "Уважаемый клиент"
        company = c.get("company") or ""
        if job_id:
            with _wa_broadcast_lock:
                if _wa_broadcast_job.get("job_id") == job_id:
                    _wa_broadcast_job["current_phone"] = str(phone or "")

        personalized_msg = _personalize_wa_text(req.message or "", client_name, company)
        personalized_params = None
        if isinstance(req.template_params, list):
            personalized_params = [
                _personalize_wa_text(p, client_name, company)
                for p in req.template_params
                if str(p or "").strip()
            ]
        res = database.send_whatsapp_message(
            to_phone=phone,
            message_text=personalized_msg,
            template_name=req.template_name,
            template_language=req.template_language or "ru",
            template_params=personalized_params,
            message_type=eff_type,
            header_image_url=req.header_image_url,
        )
        st = res.get("status") or ("accepted" if res.get("success") else "failed")
        is_ok = st in ("accepted", "sent", "delivered", "read", "simulated")
        results.append({
            "client_id": c.get("id"),
            "client_name": client_name,
            "company": company,
            "phone": phone,
            "clean_phone": res.get("log", {}).get("clean_phone") or database.normalize_whatsapp_phone(phone),
            "status": st,
            "wamid": res.get("wamid") or "",
            "detail": res.get("log", {}).get("detail") or res.get("error", "")
        })
        if job_id:
            with _wa_broadcast_lock:
                if _wa_broadcast_job.get("job_id") == job_id:
                    _wa_broadcast_job["processed"] = idx + 1
                    if is_ok:
                        _wa_broadcast_job["accepted_count"] = int(_wa_broadcast_job.get("accepted_count") or 0) + 1
                    else:
                        _wa_broadcast_job["failed_count"] = int(_wa_broadcast_job.get("failed_count") or 0) + 1

        # Anti-spam delay between consecutive messages (not after the last message)
        if delay_seconds > 0 and idx < total_batch - 1:
            if cancel_event is not None:
                if cancel_event.wait(delay_seconds):
                    break
            else:
                time.sleep(delay_seconds)

    if job_id:
        with _wa_broadcast_lock:
            if _wa_broadcast_job.get("job_id") == job_id:
                _wa_broadcast_job["status"] = "cancelled" if (cancel_event and cancel_event.is_set()) else "completed"
                _wa_broadcast_job["current_phone"] = ""
                _wa_broadcast_job["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return results

@app.get("/api/marketing/whatsapp/broadcast/status")
def get_whatsapp_broadcast_status(
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Статус рассылки доступен только Администратору")
    with _wa_broadcast_lock:
        return dict(_wa_broadcast_job)

@app.post("/api/marketing/whatsapp/broadcast/cancel")
def cancel_whatsapp_broadcast(
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Остановка рассылки доступна только Администратору")
    _wa_broadcast_cancel_event.set()
    with _wa_broadcast_lock:
        if _wa_broadcast_job.get("status") == "running":
            _wa_broadcast_job["status"] = "cancelling"
        return {"success": True, "job": dict(_wa_broadcast_job)}

@app.post("/api/marketing/whatsapp/broadcast")
def send_whatsapp_broadcast(
    req: WhatsAppBroadcastRequest,
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Массовая рассылка WhatsApp доступна только Администратору")
    eff_type = str(req.message_type or "").strip().lower()
    if eff_type not in ("template", "text"):
        eff_type = "template" if (req.template_name or "").strip() else "text"

    if eff_type == "template" and not (req.template_name or "").strip():
        raise HTTPException(status_code=400, detail="Для шаблонной рассылки укажите имя шаблона Meta (template_name)")
    if eff_type == "text" and not (req.message or "").strip():
        raise HTTPException(status_code=400, detail="Введите текст сообщения для рассылки")

    with _wa_broadcast_lock:
        if _wa_broadcast_job.get("status") == "running":
            raise HTTPException(
                status_code=409,
                detail=f"Рассылка уже выполняется ({_wa_broadcast_job.get('processed', 0)} из {_wa_broadcast_job.get('batch_size', 0)}). Дождитесь завершения или нажмите «Остановить»."
            )

    all_matched = database.select_whatsapp_broadcast_targets(
        recipient_type=req.recipient_type,
        equipment_interest_filter=req.equipment_interest_filter,
        client_ids=req.client_ids,
        template_name=req.template_name if eff_type == "template" else None,
    )
    total_matched = len(all_matched)

    try:
        batch_limit = int(req.batch_limit or 0)
    except Exception:
        batch_limit = 0
    if batch_limit < 0:
        batch_limit = 0

    try:
        delay_seconds = float(req.delay_seconds if req.delay_seconds is not None else 0.0)
    except Exception:
        delay_seconds = 0.0
    delay_seconds = max(0.0, min(60.0, delay_seconds))

    targets = all_matched[:batch_limit] if batch_limit > 0 else all_matched
    batch_size = len(targets)

    # For paced multi-message batches from UI, run sequentially in a background thread so reverse proxy never hits 504 timeout
    if bool(req.async_mode) and batch_size > 1 and delay_seconds > 0:
        job_id = uuid.uuid4().hex[:12]
        _wa_broadcast_cancel_event.clear()
        with _wa_broadcast_lock:
            _wa_broadcast_job.update({
                "status": "running",
                "job_id": job_id,
                "recipient_type": req.recipient_type,
                "message_type": eff_type,
                "template_name": req.template_name if eff_type == "template" else "",
                "total_matched": total_matched,
                "batch_size": batch_size,
                "processed": 0,
                "accepted_count": 0,
                "failed_count": 0,
                "delay_seconds": delay_seconds,
                "current_phone": "",
                "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": "",
            })
            job_snapshot = dict(_wa_broadcast_job)
        t = threading.Thread(
            target=_run_wa_broadcast_batch,
            args=(targets, req, eff_type, delay_seconds, _wa_broadcast_cancel_event, job_id),
            daemon=True,
        )
        t.start()
        return {
            "success": True,
            "background": True,
            "job": job_snapshot,
            "message_type": eff_type,
            "template_name": req.template_name if eff_type == "template" else None,
            "total_matched": total_matched,
            "total_targets": batch_size,
            "batch_limit": batch_limit,
            "delay_seconds": delay_seconds,
            "accepted_count": 0,
            "sent_count": 0,
            "results": [],
        }

    results = _run_wa_broadcast_batch(targets, req, eff_type, delay_seconds, None, None)
    accepted_count = len([r for r in results if r["status"] in ("accepted", "sent", "delivered", "read", "simulated")])
    return {
        "success": True,
        "background": False,
        "message_type": eff_type,
        "template_name": req.template_name if eff_type == "template" else None,
        "total_matched": total_matched,
        "total_targets": batch_size,
        "batch_limit": batch_limit,
        "delay_seconds": delay_seconds,
        "accepted_count": accepted_count,
        "sent_count": accepted_count,
        "results": results
    }

@app.get("/api/marketing/whatsapp/logs")
def get_whatsapp_logs_endpoint(
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
):
    effective_role = check_effective_role(x_user_role, role)
    if effective_role and effective_role != "admin":
        raise HTTPException(status_code=403, detail="Журнал рассылок доступен только Администратору")
    return database.get_whatsapp_logs()

@app.get("/api/marketing/whatsapp/chats")
def list_whatsapp_chats_endpoint(search: Optional[str] = ""):
    return database.list_whatsapp_chats(search=search or "")

@app.get("/api/marketing/whatsapp/chats/{phone}")
def get_whatsapp_chat_endpoint(phone: str, mark_read: bool = True):
    return database.get_whatsapp_chat_messages(phone, mark_read=mark_read)

@app.post("/api/marketing/whatsapp/chats/{phone}/reply")
async def reply_whatsapp_chat_endpoint(
    phone: str,
    req: WhatsAppChatReplyRequest,
    x_user_name: Optional[str] = Header(None, alias="X-User-Name"),
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
):
    eff_type = str(req.message_type or "text").strip().lower()
    if eff_type == "text" and not (req.message or "").strip():
        raise HTTPException(status_code=400, detail="Введите текст сообщения для ответа")
    if eff_type == "template" and not (req.template_name or "").strip():
        raise HTTPException(status_code=400, detail="Укажите имя шаблона Meta")

    eff_sender = (req.sender_name or x_user_name or "").strip()
    res = await run_in_threadpool(
        database.reply_whatsapp_chat,
        phone,
        req.message or "",
        eff_sender,
        eff_type,
        req.template_name,
        req.template_language or "ru",
        req.template_params,
        req.header_image_url,
    )
    try:
        await manager.broadcast({
            "type": "whatsapp_chat_updated",
            "phone": res.get("phone") or database.normalize_whatsapp_phone(phone),
            "direction": "out",
        })
    except Exception:
        pass
    return res

def _handle_whatsapp_webhook_verify(request_path: str, hub_mode: Optional[str], hub_verify_token: Optional[str], hub_challenge: Optional[str]):
    expected_token = database.get_whatsapp_verify_token()
    matched = (hub_mode == "subscribe" and bool(hub_verify_token) and hub_verify_token == expected_token)
    database.log_whatsapp_webhook_request(
        method="GET",
        path=request_path,
        status_code=200 if matched else 403,
        summary=f"Verify hub.mode={hub_mode or ''}, result={'OK' if matched else 'FORBIDDEN'}",
        payload={"hub.mode": hub_mode, "hub.challenge": hub_challenge, "token_matched": matched},
    )
    if matched:
        return PlainTextResponse(content=str(hub_challenge or ""), status_code=200)
    raise HTTPException(status_code=403, detail="Webhook verification failed")

@app.get("/api/marketing/whatsapp/webhook")
@app.get("/webhook/whatsapp")
def verify_whatsapp_webhook(
    request: Request,
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    return _handle_whatsapp_webhook_verify(request.url.path, hub_mode, hub_verify_token, hub_challenge)

@app.post("/api/marketing/whatsapp/webhook")
@app.post("/webhook/whatsapp")
async def receive_whatsapp_webhook(request: Request):
    raw_body = ""
    try:
        payload = await request.json()
    except Exception:
        try:
            raw_body = (await request.body()).decode("utf-8", errors="replace")[:2000]
        except Exception:
            raw_body = ""
        payload = {"raw_body": raw_body} if raw_body else {}
    stats = await run_in_threadpool(database.process_whatsapp_webhook, payload)
    summary = f"messages={stats.get('received_messages', 0)}, statuses={stats.get('updated_statuses', 0)}"
    await run_in_threadpool(
        database.log_whatsapp_webhook_request,
        "POST",
        request.url.path,
        200,
        summary,
        payload,
    )
    if (stats.get("received_messages") or 0) > 0 or (stats.get("updated_statuses") or 0) > 0:
        try:
            await manager.broadcast({
                "type": "whatsapp_chat_updated",
                "received_messages": stats.get("received_messages", 0),
                "updated_statuses": stats.get("updated_statuses", 0),
            })
        except Exception:
            pass
    return {"status": "ok", **stats}

class ReminderDismissRequest(BaseModel):
    deal_id: Optional[int] = None

@app.get("/api/reminders/my")
def get_my_sales_reminders(
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    x_user_name: Optional[str] = Header(None, alias="X-User-Name"),
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    role: Optional[str] = None,
    force_sync: bool = False,
):
    uid = check_effective_user_id(x_user_id)
    eff_role = check_effective_role(x_user_role, role)
    return database.get_user_sales_overdue_reminders(
        user_id=uid,
        username=x_user_name,
        role=eff_role,
        force_sync=force_sync,
    )

@app.post("/api/reminders/dismiss")
def dismiss_my_sales_reminder(
    req: Optional[ReminderDismissRequest] = None,
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
):
    uid = check_effective_user_id(x_user_id)
    if not uid:
        raise HTTPException(status_code=400, detail="Не указан пользователь")
    deal_id = req.deal_id if req else None
    return database.dismiss_user_sales_reminder(uid, deal_id)
