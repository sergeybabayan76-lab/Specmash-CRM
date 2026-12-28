"""Database management and models for the Specmash CRM."""

import os
import json
import hashlib
import queue
import secrets
import time
from datetime import datetime
from decimal import Decimal
import re
from typing import List, Dict, Any, Optional
from urllib.parse import quote
import httpx
try:
    import psycopg
    from psycopg import sql as psycopg_sql
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    psycopg_sql = None
    dict_row = None

_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=_env_path, override=False)
except ImportError:
    pass

def get_database_url() -> str:
    return os.getenv("DATABASE_URL", "").strip().strip("'\"`")


DATABASE_URL = get_database_url()
DATABASE_READY = bool(DATABASE_URL)
BASELINE_SCHEMA_VERSION = "20261029_initial_schema"
MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")


class LocalResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload if payload is not None else []
        self.text = text or json.dumps(self._payload, default=str)

    def json(self):
        return self._payload

def check_connection() -> Dict[str, Any]:
    if not get_database_url():
        return {
            "connected": False,
            "error": "DATABASE_URL не найдена в переменных окружения",
        }
    try:
        with _database_connection() as connection:
            connection.execute("SELECT 1")
        return {"connected": True, "database": "PostgreSQL"}
    except Exception as e:
        return {"connected": False, "error": str(e), "database": "PostgreSQL"}

DEFAULT_SETTINGS = {
    "company_name": "СТО Спецмаш",
    "company_slogan": "Сервис спецтехники, грузовых авто и оборудования",
    "company_phone": "+374 99 999999",
    "company_email": "info@specmash-sto.am",
    "company_address": "г. Ереван, ул. Себастия, 12",
    "company_tin": "02589412",
    "currency": "AMD",
    "default_responsible": "Сергей Бабаян (Директор)",
    "warranty_months": "6",
    "logo_url": "",
    "auth_icon": "wrench",
    "auth_logo_url": "",
}

_CONN_POOL: "queue.LifoQueue[Any]" = queue.LifoQueue(maxsize=12)

def _database_connection():
    if psycopg is None:
        raise RuntimeError("Package psycopg[binary] is not installed")
    if not get_database_url():
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(get_database_url(), connect_timeout=15, row_factory=dict_row)

def _acquire_connection():
    while True:
        try:
            conn = _CONN_POOL.get_nowait()
        except queue.Empty:
            return _database_connection()
        try:
            if getattr(conn, "closed", False) or getattr(conn, "broken", False):
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

def _release_connection(conn) -> None:
    if conn is None:
        return
    try:
        if getattr(conn, "closed", False) or getattr(conn, "broken", False):
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            conn.rollback()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            _CONN_POOL.put_nowait(conn)
        except queue.Full:
            conn.close()
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def _parse_filters(params: Dict[str, Any]) -> tuple[list[str], list[Any]]:
    clauses, values = [], []
    for key, raw_value in params.items():
        if key in {"select", "order", "limit"}:
            continue
        if key == "or":
            inner = str(raw_value).strip()
            if inner.startswith("(") and inner.endswith(")"):
                inner = inner[1:-1]
            or_clauses = []
            for part in re.split(r",(?=[a-zA-Z_][a-zA-Z0-9_]*\.)", inner):
                col, _, rest = part.strip().partition(".")
                op, _, val = rest.partition(".")
                if not col or not op:
                    continue
                if op == "eq":
                    or_clauses.append(f'"{col}" = %s')
                    values.append(val)
                elif op == "ilike":
                    sql_val = val.replace("*", "%")
                    if "%" not in sql_val:
                        sql_val = f"%{sql_val}%"
                    or_clauses.append(f'"{col}" ILIKE %s')
                    values.append(sql_val)
            if or_clauses:
                clauses.append("(" + " OR ".join(or_clauses) + ")")
            continue
        operator, _, value = str(raw_value).partition(".")
        if operator == "eq":
            clauses.append(f'"{key}" = %s')
            values.append(value)
        elif operator == "ilike":
            sql_value = value.replace("*", "%")
            clauses.append(f'"{key}" ILIKE %s')
            values.append(sql_value)
        elif operator == "in":
            items = value.strip("()").split(",") if value else []
            if items:
                clauses.append(f'"{key}" IN ({",".join(["%s"] * len(items))})')
                values.extend(items)
    return clauses, values


class LocalDatabaseClient:
    """Small database client preserving the existing repository data API with connection pooling."""

    def __enter__(self):
        self.connection = _acquire_connection()
        return self

    def __exit__(self, *_):
        _release_connection(self.connection)
        self.connection = None

    @staticmethod
    def _row_dict(row: Any, columns: Any = None) -> Dict[str, Any]:
        raw = row if isinstance(row, dict) else dict(zip([column.name for column in columns or []], row))
        out = {}
        for k, v in raw.items():
            if isinstance(v, Decimal):
                fval = round(float(v), 2)
                if k in ("quantity", "min_threshold") and fval.is_integer():
                    out[k] = int(fval)
                else:
                    out[k] = fval
            else:
                out[k] = v
        return out

    def get(self, path: str, params: Optional[Dict[str, Any]] = None):
        table = path.strip("/").split("?", 1)[0]
        params = params or {}
        clauses, values = _parse_filters(params)
        query = f"SELECT * FROM public.{psycopg_sql.Identifier(table).as_string(self.connection)}"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        order = str(params.get("order", ""))
        if order:
            column, _, direction = order.partition(".")
            query += f" ORDER BY {psycopg_sql.Identifier(column).as_string(self.connection)} {'DESC' if direction == 'desc' else 'ASC'}"
        if params.get("limit"):
            query += " LIMIT %s"
            values.append(int(params["limit"]))
        try:
            cursor = self.connection.execute(query, values)
            result = [self._row_dict(row, cursor.description) for row in cursor.fetchall()]
            select = str(params.get("select", ""))
            relation_map = {
                ("deals", "clients"): ("client_id", "clients"),
                ("deals", "equipment"): ("equipment_id", "equipment"),
                ("deal_parts", "parts"): ("part_id", "parts"),
                ("stock_movements", "parts"): ("part_id", "parts"),
                ("equipment", "clients"): ("client_id", "clients"),
            }
            for (parent, relation), (foreign_key, related_table) in relation_map.items():
                if parent != table or f"{relation}(" not in select:
                    continue
                ids = {row.get(foreign_key) for row in result if row.get(foreign_key) is not None}
                related = {}
                if ids:
                    related_cursor = self.connection.execute(
                        f"SELECT * FROM public.{related_table} WHERE id = ANY(%s)",
                        (list(ids),),
                    )
                    related_rows = related_cursor.fetchall()
                    related = {
                        self._row_dict(row, related_cursor.description)["id"]:
                        self._row_dict(row, related_cursor.description)
                        for row in related_rows
                    }
                for row in result:
                    row[relation] = related.get(row.get(foreign_key))
            return LocalResponse(200, result)
        except Exception as exc:
            return LocalResponse(400, [], str(exc))

    def post(self, path: str, json: Any = None, headers: Optional[Dict[str, str]] = None):
        table = path.strip("/")
        records = json if isinstance(json, list) else [json or {}]
        try:
            result = []
            for record in records:
                columns = list(record)
                identifiers = ", ".join(psycopg_sql.Identifier(c).as_string(self.connection) for c in columns)
                placeholders = ", ".join(["%s"] * len(columns))
                conflict = ""
                if headers and "resolution=merge-duplicates" in headers.get("Prefer", ""):
                    conflict_target = '("key")' if table == "settings" else ""
                    conflict = " ON CONFLICT DO UPDATE SET " + ", ".join(
                        f"{psycopg_sql.Identifier(c).as_string(self.connection)} = EXCLUDED.{psycopg_sql.Identifier(c).as_string(self.connection)}"
                        for c in columns if c != "id"
                    )
                    conflict = conflict.replace(
                        " ON CONFLICT DO UPDATE SET",
                        f" ON CONFLICT {conflict_target} DO UPDATE SET",
                    )
                query = f"INSERT INTO public.{psycopg_sql.Identifier(table).as_string(self.connection)} ({identifiers}) VALUES ({placeholders}){conflict} RETURNING *"
                cursor = self.connection.execute(query, [record[c] for c in columns])
                row = cursor.fetchone()
                result.append(self._row_dict(row, cursor.description))
            self.connection.commit()
            return LocalResponse(201, result)
        except Exception as exc:
            self.connection.rollback()
            err_str = str(exc)
            if "invalid input syntax for type integer" in err_str and table in ("parts", "deal_parts", "stock_movements"):
                try:
                    self.connection.execute("ALTER TABLE public.parts ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)")
                    self.connection.execute("ALTER TABLE public.parts ALTER COLUMN min_threshold TYPE numeric(14, 2) USING min_threshold::numeric(14, 2)")
                    self.connection.execute("ALTER TABLE public.deal_parts ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)")
                    self.connection.execute("ALTER TABLE public.stock_movements ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)")
                    self.connection.commit()
                    return self.post(path, json=json, headers=headers)
                except Exception:
                    self.connection.rollback()
            return LocalResponse(400, [], err_str)

    def patch(self, path: str, json: Dict[str, Any] = None):
        table, _, query_string = path.strip("/").partition("?")
        params = dict(item.split("=", 1) for item in query_string.split("&") if "=" in item)
        clauses, values = _parse_filters(params)
        assignments = ", ".join(f"{psycopg_sql.Identifier(k).as_string(self.connection)} = %s" for k in json or {})
        values = list((json or {}).values()) + values
        query = f"UPDATE public.{psycopg_sql.Identifier(table).as_string(self.connection)} SET {assignments}"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        try:
            self.connection.execute(query, values)
            self.connection.commit()
            return LocalResponse(204, [])
        except Exception as exc:
            self.connection.rollback()
            err_str = str(exc)
            if "invalid input syntax for type integer" in err_str and table in ("parts", "deal_parts", "stock_movements"):
                try:
                    self.connection.execute("ALTER TABLE public.parts ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)")
                    self.connection.execute("ALTER TABLE public.parts ALTER COLUMN min_threshold TYPE numeric(14, 2) USING min_threshold::numeric(14, 2)")
                    self.connection.execute("ALTER TABLE public.deal_parts ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)")
                    self.connection.execute("ALTER TABLE public.stock_movements ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)")
                    self.connection.commit()
                    return self.patch(path, json=json)
                except Exception:
                    self.connection.rollback()
            return LocalResponse(400, [], err_str)

    def delete(self, path: str):
        table, _, query_string = path.strip("/").partition("?")
        params = dict(item.split("=", 1) for item in query_string.split("&") if "=" in item)
        clauses, values = _parse_filters(params)
        query = f"DELETE FROM public.{psycopg_sql.Identifier(table).as_string(self.connection)}"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        try:
            self.connection.execute(query, values)
            self.connection.commit()
            return LocalResponse(204, [])
        except Exception as exc:
            self.connection.rollback()
            return LocalResponse(400, [], str(exc))


def get_database_client() -> LocalDatabaseClient:
    return LocalDatabaseClient()

def init_db():
    """Create the local PostgreSQL schema on startup and bootstrap one admin."""
    initialize_schema()
    ensure_bootstrap_admin()

def initialize_schema() -> None:
    """Apply the baseline once, then apply each pending versioned migration."""
    if psycopg is None:
        raise RuntimeError("Package psycopg is not installed. Run: pip install -r requirements.txt")

    database_url = get_database_url()
    if not database_url:
        raise RuntimeError(
            "DATABASE_URL is not configured. Add the local PostgreSQL connection URI."
        )

    with psycopg.connect(database_url, connect_timeout=15) as connection:
        with connection.transaction():
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS public.schema_migrations (
                    version text PRIMARY KEY,
                    applied_at timestamptz NOT NULL DEFAULT now(),
                    checksum text NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                "ALTER TABLE public.schema_migrations "
                "ADD COLUMN IF NOT EXISTS checksum text NOT NULL DEFAULT ''"
            )
            connection.execute("SELECT pg_advisory_xact_lock(738291)")

            baseline = connection.execute(
                "SELECT checksum FROM public.schema_migrations WHERE version = %s",
                (BASELINE_SCHEMA_VERSION,),
            ).fetchone()
            schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
            with open(schema_path, "r", encoding="utf-8") as schema_file:
                schema_sql = schema_file.read()
            schema_checksum = hashlib.sha256(schema_sql.encode("utf-8")).hexdigest()
            if baseline is None:
                if not schema_sql.strip():
                    raise RuntimeError("schema.sql is empty")
                connection.execute(schema_sql)
                connection.execute(
                    "INSERT INTO public.schema_migrations (version, checksum) "
                    "VALUES (%s, %s) ON CONFLICT (version) DO NOTHING",
                    (BASELINE_SCHEMA_VERSION, schema_checksum),
                )
            elif not baseline[0]:
                connection.execute(
                    "UPDATE public.schema_migrations SET checksum = %s WHERE version = %s",
                    (schema_checksum, BASELINE_SCHEMA_VERSION),
                )

            migration_files = sorted(
                name for name in os.listdir(MIGRATIONS_DIR)
                if name.endswith(".sql") and os.path.isfile(os.path.join(MIGRATIONS_DIR, name))
            ) if os.path.isdir(MIGRATIONS_DIR) else []

            for filename in migration_files:
                version = filename[:-4]
                path = os.path.join(MIGRATIONS_DIR, filename)
                with open(path, "r", encoding="utf-8") as migration_file:
                    migration_sql = migration_file.read()
                checksum = hashlib.sha256(migration_sql.encode("utf-8")).hexdigest()
                applied = connection.execute(
                    "SELECT checksum FROM public.schema_migrations WHERE version = %s",
                    (version,),
                ).fetchone()
                if applied:
                    if applied[0] and applied[0] != checksum:
                        raise RuntimeError(
                            f"Migration {filename} was changed after it was applied. "
                            "Create a new migration instead of editing an old one."
                        )
                    continue
                if not migration_sql.strip():
                    raise RuntimeError(f"Migration {filename} is empty")
                connection.execute(migration_sql)
                connection.execute(
                    "INSERT INTO public.schema_migrations (version, checksum) VALUES (%s, %s)",
                    (version, checksum),
                )

            # Ensure users_role_check allows sales_manager on existing databases
            connection.execute(
                "ALTER TABLE public.users DROP CONSTRAINT IF EXISTS users_role_check"
            )
            connection.execute(
                "ALTER TABLE public.users ADD CONSTRAINT users_role_check "
                "CHECK (role IN ('admin', 'moderator', 'manager', 'mechanic', 'sales_manager'))"
            )

            # Ensure quantity columns support fractional values (e.g., 0.5 L for oils/fluids)
            connection.execute(
                "ALTER TABLE public.parts ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)"
            )
            connection.execute(
                "ALTER TABLE public.parts ALTER COLUMN min_threshold TYPE numeric(14, 2) USING min_threshold::numeric(14, 2)"
            )
            connection.execute(
                "ALTER TABLE public.deal_parts ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)"
            )
            connection.execute(
                "ALTER TABLE public.stock_movements ALTER COLUMN quantity TYPE numeric(14, 2) USING quantity::numeric(14, 2)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS public.sales_equipment (
                    id integer PRIMARY KEY,
                    name text NOT NULL,
                    category text NOT NULL DEFAULT 'Спецтехника',
                    sku_code text NOT NULL DEFAULT '',
                    selling_price numeric(14, 2) NOT NULL DEFAULT 0,
                    vat_rate integer NOT NULL DEFAULT 20,
                    vat_mode text NOT NULL DEFAULT 'included',
                    notes text NOT NULL DEFAULT '',
                    created_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            # Performance indexes for fast deal/client/part lookups and history queries
            for idx_sql in (
                "CREATE INDEX IF NOT EXISTS idx_deals_client_id ON public.deals (client_id)",
                "CREATE INDEX IF NOT EXISTS idx_deals_equipment_id ON public.deals (equipment_id)",
                "CREATE INDEX IF NOT EXISTS idx_deals_stage ON public.deals (stage)",
                "CREATE INDEX IF NOT EXISTS idx_deal_parts_deal_id ON public.deal_parts (deal_id)",
                "CREATE INDEX IF NOT EXISTS idx_deal_parts_part_id ON public.deal_parts (part_id)",
                "CREATE INDEX IF NOT EXISTS idx_stock_movements_part_id ON public.stock_movements (part_id)",
                "CREATE INDEX IF NOT EXISTS idx_stock_movements_deal_id ON public.stock_movements (deal_id)",
                "CREATE INDEX IF NOT EXISTS idx_equipment_client_id ON public.equipment (client_id)",
                "CREATE INDEX IF NOT EXISTS idx_tasks_deal_id ON public.tasks (deal_id)",
                "CREATE INDEX IF NOT EXISTS idx_tasks_client_id ON public.tasks (client_id)",
            ):
                try:
                    connection.execute(idx_sql)
                except Exception:
                    pass
        connection.commit()

def ensure_bootstrap_admin() -> None:
    """Create only the explicitly configured first administrator, never demo accounts."""
    username = os.getenv("BOOTSTRAP_ADMIN_USERNAME", "").strip().lower()
    password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")
    if not username or not password:
        return
    if get_user_by_username(username):
        return
    create_user({
        "username": username,
        "password": password,
        "full_name": "Администратор",
        "role": "admin",
        "phone": "",
    })

def hash_password(password: str, salt: Optional[str] = None) -> tuple[str, str]:
    if not salt:
        salt = secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac(
        'sha256',
        password.encode('utf-8'),
        salt.encode('utf-8'),
        100000
    ).hex()
    return hashed, salt

def verify_password(password: str, hashed: str, salt: str) -> bool:
    new_hash, _ = hash_password(password, salt)
    return secrets.compare_digest(new_hash, hashed)

def get_next_id(client: LocalDatabaseClient, table: str) -> int:
    try:
        r = client.get(f"/{table}", params={"select": "id", "order": "id.desc", "limit": "1"})
        data = r.json()
        if data and isinstance(data, list) and len(data) > 0:
            return int(data[0].get("id", 0)) + 1
    except Exception:
        pass
    return 1

# ==================== USERS & AUTH ====================

_blocked_users_cache: Optional[set] = None
_blocked_users_cache_ts: float = 0.0
_BLOCKED_CACHE_TTL = 2.0

def is_protected_user(user: Optional[Dict[str, Any]]) -> bool:
    if not user or not isinstance(user, dict):
        return False
    raw_name = str(user.get("full_name") or "").strip().lower().replace("ё", "е")
    norm_name = re.sub(r"\s+", " ", raw_name)
    if not norm_name:
        return False
    if "сергей бабаян" in norm_name or "бабаян сергей" in norm_name:
        return True
    return ("сергей" in norm_name) and ("бабаян" in norm_name)

def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    if not DATABASE_READY:
        return None
    with get_database_client() as client:
        r = client.get("/users", params={"id": f"eq.{int(user_id)}", "limit": "1"})
        users = r.json() if r.status_code == 200 else []
        if users and isinstance(users, list) and len(users) > 0:
            u = users[0]
            protected = is_protected_user(u)
            u["is_protected"] = protected
            u["is_blocked"] = False if protected else is_user_blocked(int(u["id"]))
            return u
    return None

def get_blocked_user_ids(force_refresh: bool = False) -> set:
    global _blocked_users_cache, _blocked_users_cache_ts
    now = time.time()
    if (not force_refresh) and (_blocked_users_cache is not None) and ((now - _blocked_users_cache_ts) < _BLOCKED_CACHE_TTL):
        return set(_blocked_users_cache)
    if not DATABASE_READY:
        return set()
    blocked_ids = set()
    try:
        with get_database_client() as client:
            sr = client.get("/settings", params={"select": "key,value"})
            if sr.status_code == 200:
                for item in sr.json() or []:
                    k = str(item.get("key") or "")
                    if k.startswith("user_blocked_"):
                        uid_part = k[len("user_blocked_"):]
                        val = str(item.get("value") or "").strip().lower()
                        if uid_part.isdigit() and val in ("1", "true", "yes"):
                            blocked_ids.add(int(uid_part))
        _blocked_users_cache = set(blocked_ids)
        _blocked_users_cache_ts = now
    except Exception:
        if _blocked_users_cache is not None:
            return set(_blocked_users_cache)
    return blocked_ids

def is_user_blocked(user_id: Optional[int], force_refresh: bool = False) -> bool:
    if user_id is None:
        return False
    try:
        uid = int(user_id)
    except Exception:
        return False
    if uid <= 0:
        return False
    return uid in get_blocked_user_ids(force_refresh=force_refresh)

def set_user_blocked(user_id: int, is_blocked: bool) -> Dict[str, Any]:
    global _blocked_users_cache, _blocked_users_cache_ts
    uid = int(user_id)
    user = get_user_by_id(uid)
    if not user:
        raise KeyError("Сотрудник не найден")
    if is_blocked and is_protected_user(user):
        raise ValueError("Сотрудника «Сергей Бабаян» нельзя заблокировать")

    flag = bool(is_blocked)
    save_setting(f"user_blocked_{uid}", "1" if flag else "0")

    current_cache = set(_blocked_users_cache) if _blocked_users_cache is not None else get_blocked_user_ids(force_refresh=True)
    if flag:
        current_cache.add(uid)
    else:
        current_cache.discard(uid)
    _blocked_users_cache = current_cache
    _blocked_users_cache_ts = time.time()

    full_name = user.get("full_name") or user.get("username") or f"ID {uid}"
    return {
        "id": uid,
        "username": user.get("username") or "",
        "full_name": full_name,
        "is_blocked": flag,
        "message": f"Доступ сотрудника «{full_name}» заблокирован" if flag else f"Доступ сотрудника «{full_name}» разблокирован",
    }

def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    if not DATABASE_READY:
        return None
    with get_database_client() as client:
        r = client.get("/users", params={"username": f"ilike.{username.strip()}", "limit": "1"})
        users = r.json()
        if users and isinstance(users, list) and len(users) > 0:
            u = users[0]
            protected = is_protected_user(u)
            u["is_protected"] = protected
            u["is_blocked"] = False if protected else is_user_blocked(u.get("id"), force_refresh=True)
            return u
    return None

def list_users() -> List[Dict[str, Any]]:
    if not DATABASE_READY:
        return []
    with get_database_client() as client:
        r = client.get("/users", params={"select": "id,username,full_name,role,phone,created_at", "order": "id.asc"})
        users = r.json() if r.status_code == 200 else []
        perms_by_key: Dict[str, Any] = {}
        blocked_ids = set()
        try:
            sr = client.get("/settings", params={"select": "*"})
            if sr.status_code == 200:
                for item in sr.json() or []:
                    k = str(item.get("key") or "")
                    if k.startswith("user_perms_"):
                        perms_by_key[k] = item.get("value")
                    elif k.startswith("user_blocked_"):
                        uid_part = k[len("user_blocked_"):]
                        val = str(item.get("value") or "").strip().lower()
                        if uid_part.isdigit() and val in ("1", "true", "yes"):
                            blocked_ids.add(int(uid_part))
        except Exception:
            pass
        global _blocked_users_cache, _blocked_users_cache_ts
        _blocked_users_cache = set(blocked_ids)
        _blocked_users_cache_ts = time.time()
        for u in users:
            uid = u.get("id")
            urole = u.get("role") or "mechanic"
            base_p = dict(DEFAULT_ROLE_PERMISSIONS.get(urole, DEFAULT_ROLE_PERMISSIONS["mechanic"]))
            raw_custom = perms_by_key.get(f"user_perms_{uid}")
            if raw_custom:
                try:
                    custom = json.loads(raw_custom) if isinstance(raw_custom, str) else raw_custom
                    if isinstance(custom, dict):
                        base_p.update(custom)
                        if "sales_catalog" not in custom and "deals_sales" in custom:
                            base_p["sales_catalog"] = bool(custom["deals_sales"])
                except Exception:
                    pass
            if urole == "admin":
                for pk in base_p:
                    base_p[pk] = True
            protected = is_protected_user(u)
            u["permissions"] = base_p
            u["is_protected"] = protected
            u["is_blocked"] = False if protected else (int(uid) in blocked_ids if uid is not None else False)
        return users

def create_user(data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        existing = get_user_by_username(data["username"])
        if existing:
            raise ValueError("Пользователь с таким логином уже существует!")
        
        salt = secrets.token_hex(16)
        p_hash, salt = hash_password(data["password"], salt)
        next_id = get_next_id(client, "users")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        payload = {
            "id": next_id,
            "username": data["username"].strip().lower(),
            "password_hash": p_hash,
            "salt": salt,
            "full_name": data.get("full_name", "").strip(),
            "role": data.get("role", "mechanic"),
            "phone": data.get("phone", "").strip(),
            "created_at": now_str
        }
        r = client.post("/users", json=payload)
        if r.status_code not in (200, 201) and "users_role_check" in (r.text or ""):
            try:
                client.connection.execute("ALTER TABLE public.users DROP CONSTRAINT IF EXISTS users_role_check")
                client.connection.execute(
                    "ALTER TABLE public.users ADD CONSTRAINT users_role_check "
                    "CHECK (role IN ('admin', 'moderator', 'manager', 'mechanic', 'sales_manager'))"
                )
                client.connection.commit()
                r = client.post("/users", json=payload)
            except Exception:
                pass
        if r.status_code not in (200, 201):
            raise Exception(r.text)
        res = r.json()
        return res[0] if isinstance(res, list) else res

def update_user(user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        payload = {}
        if "full_name" in data and data["full_name"]:
            payload["full_name"] = data["full_name"].strip()
        if "role" in data and data["role"]:
            payload["role"] = data["role"]
        if "phone" in data:
            payload["phone"] = data["phone"].strip()
        if "password" in data and data["password"]:
            salt = secrets.token_hex(16)
            p_hash, salt = hash_password(data["password"], salt)
            payload["password_hash"] = p_hash
            payload["salt"] = salt
        
        r = client.patch(f"/users?id=eq.{user_id}", json=payload)
        if r.status_code not in (200, 204) and "users_role_check" in (r.text or ""):
            try:
                client.connection.execute("ALTER TABLE public.users DROP CONSTRAINT IF EXISTS users_role_check")
                client.connection.execute(
                    "ALTER TABLE public.users ADD CONSTRAINT users_role_check "
                    "CHECK (role IN ('admin', 'moderator', 'manager', 'mechanic', 'sales_manager'))"
                )
                client.connection.commit()
                r = client.patch(f"/users?id=eq.{user_id}", json=payload)
            except Exception:
                pass
        if r.status_code not in (200, 204):
            raise Exception(r.text)
        return {"id": user_id, "message": "Сотрудник обновлен"}

def delete_user(user_id: int) -> Dict[str, Any]:
    global _blocked_users_cache
    with get_database_client() as client:
        r = client.delete(f"/users?id=eq.{user_id}")
        if _blocked_users_cache is not None:
            _blocked_users_cache.discard(int(user_id))
        return {"id": user_id, "message": "Сотрудник удален"}

# ==================== SETTINGS ====================

def get_settings() -> Dict[str, Any]:
    if not DATABASE_READY:
        return dict(DEFAULT_SETTINGS)
    with get_database_client() as client:
        r = client.get("/settings", params={"select": "*"})
        settings_dict = dict(DEFAULT_SETTINGS)
        if r.status_code == 200:
            for item in r.json():
                settings_dict[item["key"]] = item["value"]
        return settings_dict

def update_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    if not DATABASE_READY:
        return {"message": "DATABASE_SECRET_KEY не настроен"}
    with get_database_client() as client:
        for key, value in payload.items():
            if value is not None:
                response = client.post(
                    "/settings",
                    json={"key": key, "value": str(value).strip()},
                    headers={"Prefer": "resolution=merge-duplicates"},
                )
                if response.status_code >= 400:
                    raise RuntimeError(f"Не удалось сохранить настройку {key}: {response.text}")
        return {"message": "Основные настройки программы успешно сохранены"}

def save_setting(key: str, value: Any) -> Dict[str, Any]:
    return update_settings({key: value})

def get_system_stats() -> Dict[str, Any]:
    if not DATABASE_READY:
        return {
            "version": "1.2.4.7 (PostgreSQL)",
            "db_type": "PostgreSQL (Docker)",
            "configured": False,
            "message": "Пожалуйста, добавьте DATABASE_URL в переменные окружения",
            "db_size_kb": 0.0,
            "counts": {"clients": 0, "equipment": 0, "parts": 0, "deals": 0, "users": 0, "tasks": 0}
        }
    with get_database_client() as client:
        def count(table: str) -> int:
            try:
                cur = client.connection.execute(
                    f"SELECT COUNT(*) AS cnt FROM public.{psycopg_sql.Identifier(table).as_string(client.connection)}"
                )
                row = cur.fetchone()
                if isinstance(row, dict):
                    return int(row.get("cnt") or 0)
                return int(row[0]) if row else 0
            except Exception:
                try:
                    client.connection.rollback()
                except Exception:
                    pass
                return 0

        return {
            "version": "1.2.4.7 (PostgreSQL)",
            "db_type": "PostgreSQL (Docker)",
            "db_size_kb": 128.0,
            "counts": {
                "clients": count("clients"),
                "equipment": count("equipment"),
                "parts": count("parts"),
                "deals": count("deals"),
                "users": count("users"),
                "tasks": count("tasks"),
            }
        }

# ==================== CLIENTS ====================

def normalize_client_contacts(contacts: Any, fallback_secondary: str = "") -> List[Dict[str, str]]:
    result: List[Dict[str, str]] = []
    if isinstance(contacts, list):
        for item in contacts:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                position = str(item.get("position") or "").strip()
                phone = str(item.get("phone") or "").strip()
                if name or position or phone:
                    result.append({
                        "name": name,
                        "position": position,
                        "phone": phone,
                    })
    if not result and fallback_secondary and str(fallback_secondary).strip():
        result.append({
            "name": str(fallback_secondary).strip(),
            "position": "",
            "phone": "",
        })
    return result

def format_client_contacts_summary(contacts: List[Dict[str, str]], fallback_secondary: str = "") -> str:
    if not contacts:
        return (fallback_secondary or "").strip()
    parts = []
    for c in contacts:
        name = (c.get("name") or "").strip()
        pos = (c.get("position") or "").strip()
        ph = (c.get("phone") or "").strip()
        label = name
        details = [x for x in (pos, ph) if x]
        if details:
            label = f"{name} ({', '.join(details)})" if name else ", ".join(details)
        if label:
            parts.append(label)
    return "; ".join(parts)

def normalize_client_priority_category(val: Optional[str]) -> str:
    raw = str(val or "").strip().lower()
    if raw in ("priority", "приоритет", "vip", "high"):
        return "priority"
    if raw in ("unreliable", "ненадежный", "ненадёжный", "bad", "risk"):
        return "unreliable"
    return "standard"

def normalize_client_interested_equipment_types(val: Any) -> List[str]:
    if not val:
        return []
    raw_items: List[str] = []
    if isinstance(val, str):
        raw_items = [part.strip() for part in re.split(r"[,;/]+", val) if part.strip()]
    elif isinstance(val, (list, tuple, set)):
        for item in val:
            if item is not None and str(item).strip():
                raw_items.append(str(item).strip())
    else:
        raw_items = [str(val).strip()]

    found = set()
    for item in raw_items:
        low = item.lower()
        if low in ("agriculture", "сельхоз", "сельхозтехника", "сельскохозяйственная", "сх", "с/х", "agro", "agri") or "сельхоз" in low:
            found.add("agriculture")
        elif low in ("construction", "строительная", "строительная техника", "стройтехника", "строй", "строительно-дорожная", "build") or "строит" in low:
            found.add("construction")
    ordered = []
    for key in ("agriculture", "construction"):
        if key in found:
            ordered.append(key)
    return ordered

def serialize_client_notes(
    notes: str,
    inn: str = "",
    bank_name: str = "",
    bank_account: str = "",
    secondary_contact: str = "",
    position: str = "",
    contacts: Optional[List[Dict[str, Any]]] = None,
    priority_category: str = "standard",
    interested_equipment_types: Optional[List[str]] = None,
) -> str:
    clean_notes = (notes or "").strip()
    clean_notes = re.sub(r'\[CLIENT_REQUISITES:\{.*\}\]', '', clean_notes, flags=re.DOTALL).strip()
    clean_notes = re.sub(r'\[CLIENT_REQUISITES:.*?\]', '', clean_notes, flags=re.DOTALL).strip()
    meta: Dict[str, Any] = {}
    if inn and str(inn).strip():
        meta["inn"] = str(inn).strip()
    if bank_name and str(bank_name).strip():
        meta["bank_name"] = str(bank_name).strip()
    if bank_account and str(bank_account).strip():
        meta["bank_account"] = str(bank_account).strip()
    if position and str(position).strip():
        meta["position"] = str(position).strip()
    norm_prio = normalize_client_priority_category(priority_category)
    if norm_prio != "standard":
        meta["priority_category"] = norm_prio
    norm_interests = normalize_client_interested_equipment_types(interested_equipment_types)
    if norm_interests:
        meta["interested_equipment_types"] = norm_interests
    norm_contacts = normalize_client_contacts(contacts, fallback_secondary=secondary_contact)
    if norm_contacts:
        meta["contacts"] = norm_contacts
        meta["secondary_contact"] = format_client_contacts_summary(norm_contacts, secondary_contact)
    elif secondary_contact and str(secondary_contact).strip():
        meta["secondary_contact"] = str(secondary_contact).strip()
    if meta:
        meta_str = f"[CLIENT_REQUISITES:{json.dumps(meta, ensure_ascii=False)}]"
        return f"{clean_notes}\n{meta_str}".strip() if clean_notes else meta_str
    return clean_notes

def extract_client_contacts_data(raw_notes: str) -> Dict[str, Any]:
    if not raw_notes:
        return {"position": "", "contacts": [], "secondary_contact": "", "priority_category": "standard", "interested_equipment_types": []}
    match = re.search(r'\[CLIENT_REQUISITES:(\{.*\})\]', raw_notes, flags=re.DOTALL) or re.search(r'\[CLIENT_REQUISITES:(.*?)\]', raw_notes, flags=re.DOTALL)
    if match:
        try:
            meta = json.loads(match.group(1))
            pos = str(meta.get("position") or "").strip()
            raw_sec = str(meta.get("secondary_contact") or "").strip()
            norm_contacts = normalize_client_contacts(meta.get("contacts"), fallback_secondary=raw_sec)
            sec_summary = format_client_contacts_summary(norm_contacts, raw_sec)
            prio_cat = normalize_client_priority_category(meta.get("priority_category"))
            interests = normalize_client_interested_equipment_types(meta.get("interested_equipment_types"))
            return {
                "position": pos,
                "contacts": norm_contacts,
                "secondary_contact": sec_summary,
                "priority_category": prio_cat,
                "interested_equipment_types": interests,
            }
        except Exception:
            pass
    return {"position": "", "contacts": [], "secondary_contact": "", "priority_category": "standard", "interested_equipment_types": []}

def extract_client_secondary_contact(raw_notes: str) -> str:
    return extract_client_contacts_data(raw_notes)["secondary_contact"]

def parse_client_notes(raw_notes: str) -> tuple[str, str, str, str]:
    if not raw_notes:
        return "", "", "", ""
    inn, bank_name, bank_account = "", "", ""
    match = re.search(r'\[CLIENT_REQUISITES:(\{.*\})\]', raw_notes, flags=re.DOTALL) or re.search(r'\[CLIENT_REQUISITES:(.*?)\]', raw_notes, flags=re.DOTALL)
    if match:
        try:
            meta = json.loads(match.group(1))
            inn = meta.get("inn", "")
            bank_name = meta.get("bank_name", "")
            bank_account = meta.get("bank_account", "")
        except Exception:
            pass
        clean_notes = re.sub(r'\[CLIENT_REQUISITES:\{.*\}\]', '', raw_notes, flags=re.DOTALL).strip()
        clean_notes = re.sub(r'\[CLIENT_REQUISITES:.*?\]', '', clean_notes, flags=re.DOTALL).strip()
        return clean_notes, inn, bank_name, bank_account

    m_inn = re.search(r'(?:ИНН|TIN)[:\s]+([0-9A-Za-z]+)', raw_notes, re.IGNORECASE)
    if m_inn:
        inn = m_inn.group(1).strip()
    m_bank = re.search(r'(?:Банк|Название банка)[:\s]+([^\n\r,]+)', raw_notes, re.IGNORECASE)
    if m_bank:
        bank_name = m_bank.group(1).strip()
    m_acc = re.search(r'(?:Счет|Счёт|Р/с|Р/С|IBAN)[:\s]+([0-9A-Za-z\s]+)', raw_notes, re.IGNORECASE)
    if m_acc:
        bank_account = m_acc.group(1).strip()

    return raw_notes.strip(), inn, bank_name, bank_account

def _client_matches_search_query(
    c: Dict[str, Any],
    clean_notes: str,
    inn: str,
    contacts_data: Dict[str, Any],
    term: str,
) -> bool:
    q = term.strip().lower()
    if not q:
        return True
    q_digits = re.sub(r"\D", "", q)

    def _phone_matches(raw_phone: Any) -> bool:
        p_str = str(raw_phone or "")
        if q in p_str.lower():
            return True
        if len(q_digits) >= 3:
            p_digits = re.sub(r"\D", "", p_str)
            if p_digits:
                if q_digits in p_digits or (len(p_digits) >= 6 and p_digits in q_digits):
                    return True
                if len(q_digits) >= 8 and len(p_digits) >= 8 and q_digits[-8:] == p_digits[-8:]:
                    return True
        return False

    text_fields = [
        c.get("name"),
        c.get("company"),
        c.get("email"),
        c.get("address"),
        inn,
        contacts_data.get("position"),
        contacts_data.get("secondary_contact"),
        clean_notes,
    ]
    for field in text_fields:
        if field and q in str(field).lower():
            return True

    if _phone_matches(c.get("phone")) or _phone_matches(contacts_data.get("secondary_contact")):
        return True

    for ct in (contacts_data.get("contacts") or []):
        if not isinstance(ct, dict):
            continue
        if q in str(ct.get("name") or "").lower():
            return True
        if q in str(ct.get("position") or "").lower():
            return True
        if _phone_matches(ct.get("phone")):
            return True

    return False

def list_clients(q: Optional[str] = None) -> List[Dict[str, Any]]:
    if not get_database_url():
        return []
    with get_database_client() as client:
        params = {
            "select": "*",
            "order": "id.desc"
        }
        term = q.strip() if q else ""

        r = client.get("/clients", params=params)
        if r.status_code != 200:
            return []

        raw_client_rows = r.json() or []
        parsed_rows = []
        for c in raw_client_rows:
            raw_notes_val = c.get("notes") or ""
            clean_notes, inn, bank_name, bank_account = parse_client_notes(raw_notes_val)
            contacts_data = extract_client_contacts_data(raw_notes_val)
            if term and not _client_matches_search_query(c, clean_notes, inn, contacts_data, term):
                continue
            parsed_rows.append((c, clean_notes, inn, bank_name, bank_account, contacts_data))

        # Load equipment and deals once to accurately hydrate each client's fleet, deals count, and revenue
        eq_r = client.get("/equipment", params={"select": "*", "order": "id.desc"})
        all_equipment = eq_r.json() if eq_r.status_code == 200 else []
        eq_by_id: Dict[int, Dict[str, Any]] = {}
        eq_by_client: Dict[int, List[Dict[str, Any]]] = {}
        for eq in all_equipment:
            eid = eq.get("id")
            if eid is not None:
                eq_by_id[int(eid)] = eq
            cid = eq.get("client_id")
            if cid is not None:
                _, eq_plate = parse_equipment_notes(eq.get("notes") or "")
                eq_by_client.setdefault(int(cid), []).append({
                    "id": eq.get("id"),
                    "name": eq.get("name") or "",
                    "category": eq.get("category") or "Спецтехника",
                    "serial_vin": eq.get("serial_vin") or "",
                    "license_plate": eq_plate,
                    "status": eq.get("status") or "Исправна",
                    "operating_hours": eq.get("operating_hours") or "",
                })

        dl_r = client.get("/deals", params={"select": "*"})
        all_deals = dl_r.json() if dl_r.status_code == 200 else []
        deals_by_client: Dict[int, List[Dict[str, Any]]] = {}
        deals_by_equipment: Dict[int, List[Dict[str, Any]]] = {}
        for d in all_deals:
            dcid = d.get("client_id")
            if dcid is not None:
                deals_by_client.setdefault(int(dcid), []).append(d)
            deid = d.get("equipment_id")
            if deid is not None:
                deals_by_equipment.setdefault(int(deid), []).append(d)

        closed_stages = {
            "completed", "ready", "invoiced", "paid", "issued", "closed",
            "parts_paid", "parts_shipped", "sales_delivered"
        }
        clients = []
        for c, clean_notes, inn, bank_name, bank_account, contacts_data in parsed_rows:
            cid = int(c["id"]) if c.get("id") is not None else 0
            client_eq_list = list(eq_by_client.get(cid, []))
            seen_eq_ids = {int(e["id"]) for e in client_eq_list if e.get("id") is not None}

            # Gather all unique deals linked directly to the client OR to any machine attached to the client
            client_deals: List[Dict[str, Any]] = []
            seen_deal_ids = set()

            for d in deals_by_client.get(cid, []):
                did = d.get("id")
                if did is not None:
                    seen_deal_ids.add(int(did))
                client_deals.append(d)
                # Also include STO equipment linked to this client through deals if not already in client_eq_list
                deq_id = d.get("equipment_id")
                if deq_id is not None and int(deq_id) in eq_by_id and int(deq_id) not in seen_eq_ids:
                    eq_obj = eq_by_id[int(deq_id)]
                    _, eq_plate = parse_equipment_notes(eq_obj.get("notes") or "")
                    seen_eq_ids.add(int(deq_id))
                    client_eq_list.append({
                        "id": eq_obj.get("id"),
                        "name": eq_obj.get("name") or "",
                        "category": eq_obj.get("category") or "Спецтехника",
                        "serial_vin": eq_obj.get("serial_vin") or "",
                        "license_plate": eq_plate,
                        "status": eq_obj.get("status") or "Исправна",
                        "operating_hours": eq_obj.get("operating_hours") or "",
                    })

            for eq_id in list(seen_eq_ids):
                for d in deals_by_equipment.get(eq_id, []):
                    did = d.get("id")
                    if did is not None and int(did) in seen_deal_ids:
                        continue
                    if did is not None:
                        seen_deal_ids.add(int(did))
                    client_deals.append(d)

            total_rev = 0.0
            rev_by_currency: Dict[str, float] = {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}
            successful_deals_count = 0
            for d in client_deals:
                raw_desc = d.get("description") or ""
                _, _, _, outcome = parse_deal_description(raw_desc, d.get("title") or "")
                stage_norm = str(d.get("stage") or "").strip().lower()
                if stage_norm in closed_stages and outcome != "failed" and stage_norm != "cancelled":
                    amt = _to_float(d.get("amount"), 0.0)
                    sales_extra = extract_deal_sales_extra(raw_desc)
                    curr = (sales_extra.get("currency") or "AMD").upper()
                    if curr not in rev_by_currency:
                        curr = "AMD"
                    total_rev += amt
                    rev_by_currency[curr] += amt
                    successful_deals_count += 1

            item = dict(c)
            item.pop("equipment", None)
            item.pop("deals", None)
            item["notes"] = clean_notes
            item["inn"] = inn
            item["bank_name"] = bank_name
            item["bank_account"] = bank_account
            item["position"] = contacts_data["position"]
            item["contacts"] = contacts_data["contacts"]
            item["secondary_contact"] = contacts_data["secondary_contact"]
            item["priority_category"] = contacts_data["priority_category"]
            item["interested_equipment_types"] = contacts_data["interested_equipment_types"]
            item["equipment_count"] = len(client_eq_list)
            item["equipment_list"] = client_eq_list
            item["deals_count"] = len(client_deals)
            item["successful_deals_count"] = successful_deals_count
            item["total_revenue"] = round(total_rev, 2)
            item["revenue_by_currency"] = {k: round(v, 2) for k, v in rev_by_currency.items()}
            clients.append(item)
        return clients

def create_client(client_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        next_id = get_next_id(client, "clients")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        pos_val = (client_data.get("position") or "").strip()
        prio_cat = normalize_client_priority_category(client_data.get("priority_category"))
        norm_interests = normalize_client_interested_equipment_types(client_data.get("interested_equipment_types"))
        raw_sec = (client_data.get("secondary_contact") or "").strip()
        norm_contacts = normalize_client_contacts(client_data.get("contacts"), fallback_secondary=raw_sec)
        sec_contact = format_client_contacts_summary(norm_contacts, raw_sec)
        serialized_notes = serialize_client_notes(
            client_data.get("notes") or "",
            inn=client_data.get("inn") or "",
            bank_name=client_data.get("bank_name") or "",
            bank_account=client_data.get("bank_account") or "",
            secondary_contact=sec_contact,
            position=pos_val,
            contacts=norm_contacts,
            priority_category=prio_cat,
            interested_equipment_types=norm_interests,
        )
        payload = {
            "id": next_id,
            "name": client_data["name"].strip(),
            "company": (client_data.get("company") or "").strip(),
            "phone": (client_data.get("phone") or "").strip(),
            "email": (client_data.get("email") or "").strip(),
            "address": (client_data.get("address") or "").strip(),
            "notes": serialized_notes,
            "created_at": now_str
        }
        r = client.post("/clients", json=payload)
        if r.status_code not in (200, 201):
            raise Exception(r.text)
        res = r.json()
        item = res[0] if isinstance(res, list) else res
        item["inn"] = client_data.get("inn") or ""
        item["bank_name"] = client_data.get("bank_name") or ""
        item["bank_account"] = client_data.get("bank_account") or ""
        item["position"] = pos_val
        item["contacts"] = norm_contacts
        item["secondary_contact"] = sec_contact
        item["priority_category"] = prio_cat
        item["interested_equipment_types"] = norm_interests
        item["notes"] = (client_data.get("notes") or "").strip()
        item["equipment_count"] = 0
        item["equipment_list"] = []
        item["deals_count"] = 0
        item["total_revenue"] = 0.0
        item["message"] = "Клиент успешно добавлен"
        return item

def get_crm_client(client_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        r = client.get("/clients", params={"id": f"eq.{client_id}", "select": "*"})
        rows = r.json()
        if not rows:
            raise KeyError("Клиент не найден")
        c = rows[0]
        raw_notes_val = c.get("notes") or ""
        clean_notes, inn, bank_name, bank_account = parse_client_notes(raw_notes_val)
        contacts_data = extract_client_contacts_data(raw_notes_val)
        c["notes"] = clean_notes
        c["inn"] = inn
        c["bank_name"] = bank_name
        c["bank_account"] = bank_account
        c["position"] = contacts_data["position"]
        c["contacts"] = contacts_data["contacts"]
        c["secondary_contact"] = contacts_data["secondary_contact"]
        c["priority_category"] = contacts_data["priority_category"]
        c["interested_equipment_types"] = contacts_data["interested_equipment_types"]

        eq_r = client.get("/equipment", params={"client_id": f"eq.{client_id}", "order": "id.desc"})
        client_eq = list(eq_r.json() if eq_r.status_code == 200 else [])
        seen_eq_ids = {int(e["id"]) for e in client_eq if e.get("id") is not None}

        dl_r = client.get("/deals", params={"client_id": f"eq.{client_id}", "select": "*,equipment(*)", "order": "id.desc"})
        raw_client_deals = list(dl_r.json() if dl_r.status_code == 200 else [])
        seen_deal_ids = {int(d["id"]) for d in raw_client_deals if d.get("id") is not None}

        for d in raw_client_deals:
            eq = d.get("equipment") or {}
            if eq and eq.get("id") is not None and int(eq["id"]) not in seen_eq_ids:
                seen_eq_ids.add(int(eq["id"]))
                client_eq.append(eq)

        # Also include deals linked to any machine attached to this client (single batch IN query instead of N+1)
        if seen_eq_ids:
            eq_ids_csv = ",".join(str(x) for x in sorted(seen_eq_ids))
            eq_dl_r = client.get("/deals", params={"equipment_id": f"in.({eq_ids_csv})", "select": "*,equipment(*)", "order": "id.desc"})
            if eq_dl_r.status_code == 200:
                for d in eq_dl_r.json() or []:
                    did = d.get("id")
                    if did is not None and int(did) in seen_deal_ids:
                        continue
                    if did is not None:
                        seen_deal_ids.add(int(did))
                    raw_client_deals.append(d)

        raw_client_deals.sort(key=lambda x: int(x.get("id") or 0), reverse=True)

        closed_stages = {
            "completed", "ready", "invoiced", "paid", "issued", "closed",
            "parts_paid", "parts_shipped", "sales_delivered"
        }
        deals = []
        total_rev = 0.0
        rev_by_currency: Dict[str, float] = {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}
        for d in raw_client_deals:
            eq = d.get("equipment") or {}
            raw_desc = d.get("description") or ""
            clean_d_desc, dtype, stype, outcome = parse_deal_description(raw_desc, d.get("title") or "")
            _, s_eq_name = extract_deal_sales_equipment(raw_desc)
            sales_extra = extract_deal_sales_extra(raw_desc)
            summary_name = format_sales_items_summary(sales_extra["sales_items"], s_eq_name)
            d["description"] = clean_d_desc
            d["deal_type"] = dtype
            d["service_type"] = stype
            d["closing_outcome"] = outcome
            d["currency"] = sales_extra["currency"]
            d["bank_name"] = sales_extra["bank_name"]
            d["equipment_name"] = summary_name if (dtype == "sales" and summary_name) else eq.get("name", "")
            d.pop("equipment", None)
            deals.append(d)

            stage_norm = str(d.get("stage") or "").strip().lower()
            if stage_norm in closed_stages and outcome != "failed" and stage_norm != "cancelled":
                amt = _to_float(d.get("amount"), 0.0)
                curr = (sales_extra.get("currency") or "AMD").upper()
                if curr not in rev_by_currency:
                    curr = "AMD"
                total_rev += amt
                rev_by_currency[curr] += amt

        for eq_item in client_eq:
            clean_eq_notes, eq_plate = parse_equipment_notes(eq_item.get("notes") or "")
            eq_item["notes"] = clean_eq_notes
            eq_item["license_plate"] = eq_plate
        c["equipment"] = client_eq
        c["deals"] = deals
        c["total_revenue"] = round(total_rev, 2)
        c["revenue_by_currency"] = {k: round(v, 2) for k, v in rev_by_currency.items()}

        tsk_r = client.get("/tasks", params={"client_id": f"eq.{client_id}", "order": "due_date.asc"})
        c["tasks"] = tsk_r.json() if tsk_r.status_code == 200 else []

        return c

get_client_by_id = get_crm_client

def update_client(client_id: int, client_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        existing_r = client.get("/clients", params={"id": f"eq.{client_id}", "select": "notes"})
        existing_notes = ""
        if existing_r.status_code == 200 and existing_r.json():
            existing_notes = existing_r.json()[0].get("notes") or ""
        old_clean, old_inn, old_bank, old_acc = parse_client_notes(existing_notes)
        old_contacts_data = extract_client_contacts_data(existing_notes)

        new_inn = client_data.get("inn") if "inn" in client_data and client_data["inn"] is not None else old_inn
        new_bank = client_data.get("bank_name") if "bank_name" in client_data and client_data["bank_name"] is not None else old_bank
        new_acc = client_data.get("bank_account") if "bank_account" in client_data and client_data["bank_account"] is not None else old_acc
        new_pos = str(client_data.get("position") or "").strip() if "position" in client_data and client_data["position"] is not None else old_contacts_data["position"]
        new_prio_cat = normalize_client_priority_category(client_data.get("priority_category")) if "priority_category" in client_data and client_data["priority_category"] is not None else old_contacts_data["priority_category"]
        new_interests = normalize_client_interested_equipment_types(client_data.get("interested_equipment_types")) if "interested_equipment_types" in client_data and client_data["interested_equipment_types"] is not None else old_contacts_data["interested_equipment_types"]
        raw_sec_in = str(client_data.get("secondary_contact") or "").strip() if "secondary_contact" in client_data and client_data["secondary_contact"] is not None else old_contacts_data["secondary_contact"]
        if "contacts" in client_data and client_data["contacts"] is not None:
            new_contacts = normalize_client_contacts(client_data["contacts"], fallback_secondary=raw_sec_in)
        elif "secondary_contact" in client_data and client_data["secondary_contact"] is not None:
            new_contacts = normalize_client_contacts([], fallback_secondary=raw_sec_in)
        else:
            new_contacts = old_contacts_data["contacts"]
        new_sec = format_client_contacts_summary(new_contacts, raw_sec_in)
        new_notes_raw = client_data.get("notes") if "notes" in client_data and client_data["notes"] is not None else old_clean

        serialized_notes = serialize_client_notes(
            new_notes_raw,
            inn=new_inn,
            bank_name=new_bank,
            bank_account=new_acc,
            secondary_contact=new_sec,
            position=new_pos,
            contacts=new_contacts,
            priority_category=new_prio_cat,
            interested_equipment_types=new_interests,
        )

        payload = {
            "name": client_data["name"].strip(),
            "company": (client_data.get("company") or "").strip(),
            "phone": client_data["phone"].strip(),
            "email": (client_data.get("email") or "").strip(),
            "address": (client_data.get("address") or "").strip(),
            "notes": serialized_notes,
        }
        r = client.patch(f"/clients?id=eq.{client_id}", json=payload)
        if r.status_code not in (200, 204):
            payload["id"] = client_id
            payload["created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            client.post("/clients", json=payload, headers={"Prefer": "resolution=merge-duplicates"})
        return {
            "id": client_id,
            **payload,
            "inn": new_inn,
            "bank_name": new_bank,
            "bank_account": new_acc,
            "position": new_pos,
            "contacts": new_contacts,
            "secondary_contact": new_sec,
            "priority_category": new_prio_cat,
            "interested_equipment_types": new_interests,
            "notes": new_notes_raw,
            "message": "Данные клиента обновлены"
        }

def delete_client(client_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        client.delete(f"/clients?id=eq.{client_id}")
        return {"id": client_id, "message": "Клиент удален"}

def merge_clients(source_client_id: int, target_client_id: int, merged_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if int(source_client_id) == int(target_client_id):
        raise ValueError("Нельзя объединить клиента с самим собой")
    with get_database_client() as client:
        target_r = client.get("/clients", params={"id": f"eq.{target_client_id}", "select": "*"})
        source_r = client.get("/clients", params={"id": f"eq.{source_client_id}", "select": "*"})
        if not target_r.json():
            raise KeyError("Целевой клиент не найден")
        if not source_r.json():
            raise KeyError("Объединяемый клиент не найден")

        target_raw = target_r.json()[0]
        source_raw = source_r.json()[0]

        t_notes, t_inn, t_bank, t_acc = parse_client_notes(target_raw.get("notes") or "")
        t_cd = extract_client_contacts_data(target_raw.get("notes") or "")
        s_notes, s_inn, s_bank, s_acc = parse_client_notes(source_raw.get("notes") or "")
        s_cd = extract_client_contacts_data(source_raw.get("notes") or "")

        # Merge contacts without losing either client's primary or additional contacts
        merged_contacts = list(t_cd["contacts"])
        seen_ct = {((c.get("name") or "").strip().lower(), re.sub(r"\D", "", str(c.get("phone") or ""))) for c in merged_contacts}

        t_name_low = (target_raw.get("name") or "").strip().lower()
        t_phone_dig = re.sub(r"\D", "", str(target_raw.get("phone") or ""))
        s_name = (source_raw.get("name") or "").strip()
        s_phone = (source_raw.get("phone") or "").strip()
        s_phone_dig = re.sub(r"\D", "", s_phone)
        if s_name and (s_name.lower() != t_name_low or (s_phone_dig and s_phone_dig != t_phone_dig)):
            key = (s_name.lower(), s_phone_dig)
            if key not in seen_ct:
                seen_ct.add(key)
                merged_contacts.append({"name": s_name, "position": s_cd["position"], "phone": s_phone})

        for ct in s_cd["contacts"]:
            key = ((ct.get("name") or "").strip().lower(), re.sub(r"\D", "", str(ct.get("phone") or "")))
            if key not in seen_ct:
                seen_ct.add(key)
                merged_contacts.append(ct)

        extra_notes = [n for n in [t_notes, s_notes] if n and n.strip()]
        combined_notes = "\n".join(dict.fromkeys(extra_notes))

        merged_interests = normalize_client_interested_equipment_types(
            list(t_cd.get("interested_equipment_types") or []) + list(s_cd.get("interested_equipment_types") or [])
        )

        final_data: Dict[str, Any] = {
            "name": (target_raw.get("name") or s_name or "Клиент").strip(),
            "company": (target_raw.get("company") or source_raw.get("company") or "").strip(),
            "phone": (target_raw.get("phone") or s_phone or "").strip(),
            "email": (target_raw.get("email") or source_raw.get("email") or "").strip(),
            "address": (target_raw.get("address") or source_raw.get("address") or "").strip(),
            "inn": t_inn or s_inn,
            "bank_name": t_bank or s_bank,
            "bank_account": t_acc or s_acc,
            "position": t_cd["position"] or s_cd["position"],
            "priority_category": t_cd["priority_category"] if t_cd["priority_category"] != "standard" else s_cd["priority_category"],
            "interested_equipment_types": merged_interests,
            "contacts": merged_contacts,
            "secondary_contact": format_client_contacts_summary(merged_contacts),
            "notes": combined_notes,
        }
        if isinstance(merged_data, dict):
            for k in ("name", "company", "phone", "email", "address", "inn", "bank_name", "bank_account", "position", "priority_category", "interested_equipment_types", "contacts", "secondary_contact", "notes"):
                if k in merged_data and merged_data[k] is not None:
                    final_data[k] = merged_data[k]

        # Reassign all linked deals, equipment, and tasks from source to target
        client.patch(f"/deals?client_id=eq.{source_client_id}", json={"client_id": int(target_client_id)})
        client.patch(f"/equipment?client_id=eq.{source_client_id}", json={"client_id": int(target_client_id)})
        client.patch(f"/tasks?client_id=eq.{source_client_id}", json={"client_id": int(target_client_id)})

        updated = update_client(int(target_client_id), final_data)
        client.delete(f"/clients?id=eq.{source_client_id}")
        updated["merged_from_id"] = int(source_client_id)
        updated["message"] = f"Клиенты успешно объединены в карточку #{target_client_id}"
        return updated

# ==================== EQUIPMENT ====================

def serialize_equipment_notes(notes: str, license_plate: str = "") -> str:
    clean_notes = (notes or "").strip()
    clean_notes = re.sub(r'\[LICENSE_PLATE:.*?\]', '', clean_notes, flags=re.DOTALL).strip()
    plate = (license_plate or "").strip()
    if plate:
        tag = f"[LICENSE_PLATE:{plate}]"
        return f"{clean_notes}\n{tag}".strip() if clean_notes else tag
    return clean_notes

def parse_equipment_notes(raw_notes: str) -> tuple[str, str]:
    if not raw_notes:
        return "", ""
    license_plate = ""
    match = re.search(r'\[LICENSE_PLATE:(.*?)\]', raw_notes, flags=re.DOTALL)
    if match:
        license_plate = match.group(1).strip()
    clean_notes = re.sub(r'\[LICENSE_PLATE:.*?\]', '', raw_notes, flags=re.DOTALL).strip()
    return clean_notes, license_plate

def list_equipment(q: Optional[str] = None, category: Optional[str] = None) -> List[Dict[str, Any]]:
    if not DATABASE_READY:
        return []
    with get_database_client() as client:
        params = {
            "select": "*,clients(name,company,phone)",
            "order": "id.desc"
        }
        if category and category != "all":
            params["category"] = f"eq.{category}"
        if q:
            term = q.strip()
            params["or"] = f"(name.ilike.*{term}*,serial_vin.ilike.*{term}*,notes.ilike.*{term}*)"

        r = client.get("/equipment", params=params)
        if r.status_code != 200:
            return []
        
        items = []
        for eq in r.json():
            cl = eq.get("clients") or {}
            item = dict(eq)
            item.pop("clients", None)
            clean_notes, license_plate = parse_equipment_notes(item.get("notes") or "")
            item["notes"] = clean_notes
            item["license_plate"] = license_plate
            item["client_name"] = cl.get("name", "")
            item["client_company"] = cl.get("company", "")
            item["client_phone"] = cl.get("phone", "")
            items.append(item)
        return items

def create_equipment(eq_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        next_id = get_next_id(client, "equipment")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        clean_notes = (eq_data.get("notes") or "").strip()
        license_plate = (eq_data.get("license_plate") or "").strip()
        serialized_notes = serialize_equipment_notes(clean_notes, license_plate=license_plate)
        payload = {
            "id": next_id,
            "client_id": eq_data.get("client_id") if eq_data.get("client_id") and eq_data.get("client_id") > 0 else None,
            "name": eq_data["name"].strip(),
            "category": eq_data.get("category", "Спецтехника"),
            "serial_vin": (eq_data.get("serial_vin") or "").strip(),
            "year": eq_data.get("year"),
            "operating_hours": (eq_data.get("operating_hours") or "").strip(),
            "status": eq_data.get("status") or "Исправна",
            "notes": serialized_notes,
            "created_at": now_str
        }
        r = client.post("/equipment", json=payload)
        if r.status_code not in (200, 201):
            raise Exception(r.text)
        res = r.json()
        item = res[0] if isinstance(res, list) else res
        item["notes"] = clean_notes
        item["license_plate"] = license_plate
        item["message"] = "Единица техники успешно зарегистрирована"
        return item

def get_equipment(eq_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        r = client.get("/equipment", params={"id": f"eq.{eq_id}", "select": "*,clients(name,company,phone)"})
        rows = r.json()
        if not rows:
            raise KeyError("Техника не найдена")
        eq = rows[0]
        cl = eq.get("clients") or {}
        eq.pop("clients", None)
        clean_notes, license_plate = parse_equipment_notes(eq.get("notes") or "")
        eq["notes"] = clean_notes
        eq["license_plate"] = license_plate
        eq["client_name"] = cl.get("name", "")
        eq["client_company"] = cl.get("company", "")
        eq["client_phone"] = cl.get("phone", "")

        dl_r = client.get("/deals", params={"equipment_id": f"eq.{eq_id}", "order": "id.desc"})
        eq["deals_history"] = dl_r.json() if dl_r.status_code == 200 else []
        return eq

def update_equipment(eq_id: int, eq_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        existing_r = client.get("/equipment", params={"id": f"eq.{eq_id}", "select": "notes"})
        existing_notes = ""
        if existing_r.status_code == 200 and existing_r.json():
            existing_notes = existing_r.json()[0].get("notes") or ""
        old_clean_notes, old_plate = parse_equipment_notes(existing_notes)
        clean_notes = (eq_data.get("notes") or "").strip() if "notes" in eq_data and eq_data["notes"] is not None else old_clean_notes
        license_plate = (eq_data.get("license_plate") or "").strip() if "license_plate" in eq_data and eq_data["license_plate"] is not None else old_plate
        serialized_notes = serialize_equipment_notes(clean_notes, license_plate=license_plate)
        payload = {
            "client_id": eq_data.get("client_id") if eq_data.get("client_id") and eq_data.get("client_id") > 0 else None,
            "name": eq_data["name"].strip(),
            "category": eq_data.get("category", "Спецтехника"),
            "serial_vin": (eq_data.get("serial_vin") or "").strip(),
            "year": eq_data.get("year"),
            "operating_hours": (eq_data.get("operating_hours") or "").strip(),
            "status": eq_data.get("status") or "Исправна",
            "notes": serialized_notes,
        }
        r = client.patch(f"/equipment?id=eq.{eq_id}", json=payload)
        if r.status_code not in (200, 204):
            payload["id"] = eq_id
            payload["created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            client.post("/equipment", json=payload, headers={"Prefer": "resolution=merge-duplicates"})
        return {"id": eq_id, **payload, "notes": clean_notes, "license_plate": license_plate, "message": "Данные по технике обновлены"}

def delete_equipment(eq_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        client.delete(f"/equipment?id=eq.{eq_id}")
        return {"id": eq_id, "message": "Техника удалена"}

# ==================== SALES EQUIPMENT CATALOG (БАЗА ТЕХНИКИ ДЛЯ ПРОДАЖИ) ====================

def _ensure_sales_equipment_table(client: LocalDatabaseClient) -> None:
    try:
        client.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS public.sales_equipment (
                id integer PRIMARY KEY,
                name text NOT NULL,
                category text NOT NULL DEFAULT 'Спецтехника',
                sku_code text NOT NULL DEFAULT '',
                selling_price numeric(14, 2) NOT NULL DEFAULT 0,
                vat_rate integer NOT NULL DEFAULT 20,
                vat_mode text NOT NULL DEFAULT 'included',
                notes text NOT NULL DEFAULT '',
                created_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        client.connection.commit()
    except Exception:
        try:
            client.connection.rollback()
        except Exception:
            pass

def normalize_sales_equipment_category(cat: Optional[str]) -> str:
    raw = (cat or "").strip()
    low = raw.lower()
    if any(k in low for k in ("сельскохоз", "сельхоз", "трактор", "комбайн", "агро")):
        return "Сельскохозяйственная техника"
    if any(k in low for k in ("строительн", "коммунальн", "экскаватор", "погрузчик", "дорожн", "спецтехник")):
        return "Строительная и коммунальная техника"
    if raw in ("Строительная и коммунальная техника", "Сельскохозяйственная техника", "Прочая техника и оборудование"):
        return raw
    return "Строительная и коммунальная техника"

def serialize_sales_equipment_notes(notes: str, currency: str = "AMD") -> str:
    clean_notes = (notes or "").strip()
    clean_notes = re.sub(r'\[CURRENCY:.*?\]', '', clean_notes, flags=re.DOTALL).strip()
    curr = (currency or "AMD").strip().upper()
    if curr not in ("AMD", "USD", "EUR"):
        curr = "AMD"
    tag = f"[CURRENCY:{curr}]"
    return f"{clean_notes}\n{tag}".strip() if clean_notes else tag

def parse_sales_equipment_notes(raw_notes: str) -> tuple[str, str]:
    if not raw_notes:
        return "", "AMD"
    curr = "AMD"
    m = re.search(r'\[CURRENCY:(.*?)\]', raw_notes, flags=re.DOTALL)
    if m:
        c_val = m.group(1).strip().upper()
        if c_val in ("AMD", "USD", "EUR"):
            curr = c_val
    clean_notes = re.sub(r'\[CURRENCY:.*?\]', '', raw_notes, flags=re.DOTALL).strip()
    return clean_notes, curr

def _enrich_sales_equipment_vat(item: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(item)
    out["category"] = normalize_sales_equipment_category(out.get("category"))
    clean_notes, notes_curr = parse_sales_equipment_notes(out.get("notes") or "")
    out["notes"] = clean_notes
    explicit_curr = str(out.get("currency") or "").strip().upper()
    out["currency"] = explicit_curr if explicit_curr in ("AMD", "USD", "EUR") else notes_curr
    price = round(_to_float(out.get("selling_price"), 0.0), 2)
    vat_rate = 0 if int(_to_float(out.get("vat_rate"), 20)) == 0 else 20
    vat_mode = "added" if str(out.get("vat_mode") or "").strip().lower() == "added" else "included"
    out["selling_price"] = price
    out["vat_rate"] = vat_rate
    out["vat_mode"] = vat_mode
    if price > 0:
        if vat_rate == 0:
            vat_amount = 0.0
            final_price = price
        elif vat_mode == "added":
            vat_amount = round(price * (vat_rate / 100.0), 2)
            final_price = round(price + vat_amount, 2)
        else:
            vat_amount = round(price * vat_rate / (100.0 + vat_rate), 2)
            final_price = price
    else:
        vat_amount = 0.0
        final_price = 0.0
    out["vat_amount"] = vat_amount
    out["price_with_vat"] = final_price
    return out

def list_sales_equipment(q: Optional[str] = None, category: Optional[str] = None) -> List[Dict[str, Any]]:
    if not DATABASE_READY:
        return []
    with get_database_client() as client:
        params: Dict[str, Any] = {"select": "*", "order": "id.desc"}
        if q:
            term = q.strip()
            params["or"] = f"(name.ilike.*{term}*,sku_code.ilike.*{term}*,category.ilike.*{term}*,notes.ilike.*{term}*)"
        r = client.get("/sales_equipment", params=params)
        if r.status_code != 200:
            _ensure_sales_equipment_table(client)
            r = client.get("/sales_equipment", params=params)
            if r.status_code != 200:
                return []
        items = [_enrich_sales_equipment_vat(row) for row in (r.json() or [])]
        if category and category != "all":
            items = [it for it in items if it.get("category") == category]
        return items

def create_sales_equipment(data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        _ensure_sales_equipment_table(client)
        next_id = get_next_id(client, "sales_equipment")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        price = round(_to_float(data.get("selling_price"), 0.0), 2)
        vat_rate = 0 if int(_to_float(data.get("vat_rate"), 20)) == 0 else 20
        vat_mode = "added" if str(data.get("vat_mode") or "").strip().lower() == "added" else "included"
        curr = str(data.get("currency") or "AMD").strip().upper()
        if curr not in ("AMD", "USD", "EUR"):
            curr = "AMD"
        clean_notes = (data.get("notes") or "").strip()
        serialized_notes = serialize_sales_equipment_notes(clean_notes, currency=curr)
        payload = {
            "id": next_id,
            "name": (data.get("name") or "").strip(),
            "category": normalize_sales_equipment_category(data.get("category")),
            "sku_code": (data.get("sku_code") or "").strip(),
            "selling_price": price,
            "vat_rate": vat_rate,
            "vat_mode": vat_mode,
            "notes": serialized_notes,
            "created_at": now_str
        }
        r = client.post("/sales_equipment", json=payload)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Ошибка сохранения техники для продажи: {r.text}")
        res = r.json()
        item = res[0] if isinstance(res, list) and res else payload
        enriched = _enrich_sales_equipment_vat({**item, "currency": curr})
        enriched["message"] = "Модель добавлена в базу техники для продажи"
        return enriched

def get_sales_equipment(item_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        _ensure_sales_equipment_table(client)
        r = client.get("/sales_equipment", params={"id": f"eq.{item_id}"})
        rows = r.json() if r.status_code == 200 else []
        if not rows:
            raise KeyError("Модель техники для продажи не найдена")
        return _enrich_sales_equipment_vat(rows[0])

def update_sales_equipment(item_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        _ensure_sales_equipment_table(client)
        existing_r = client.get("/sales_equipment", params={"id": f"eq.{item_id}", "select": "notes"})
        existing_notes = ""
        if existing_r.status_code == 200 and existing_r.json():
            existing_notes = existing_r.json()[0].get("notes") or ""
        old_clean_notes, old_curr = parse_sales_equipment_notes(existing_notes)
        curr = str(data.get("currency") or old_curr or "AMD").strip().upper()
        if curr not in ("AMD", "USD", "EUR"):
            curr = "AMD"
        clean_notes = (data.get("notes") or "").strip() if "notes" in data and data["notes"] is not None else old_clean_notes
        serialized_notes = serialize_sales_equipment_notes(clean_notes, currency=curr)
        price = round(_to_float(data.get("selling_price"), 0.0), 2)
        vat_rate = 0 if int(_to_float(data.get("vat_rate"), 20)) == 0 else 20
        vat_mode = "added" if str(data.get("vat_mode") or "").strip().lower() == "added" else "included"
        payload = {
            "name": (data.get("name") or "").strip(),
            "category": normalize_sales_equipment_category(data.get("category")),
            "sku_code": (data.get("sku_code") or "").strip(),
            "selling_price": price,
            "vat_rate": vat_rate,
            "vat_mode": vat_mode,
            "notes": serialized_notes,
        }
        r = client.patch(f"/sales_equipment?id=eq.{item_id}", json=payload)
        if r.status_code not in (200, 204):
            payload["id"] = item_id
            payload["created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            client.post("/sales_equipment", json=payload, headers={"Prefer": "resolution=merge-duplicates"})
        enriched = _enrich_sales_equipment_vat({"id": item_id, **payload, "currency": curr})
        enriched["message"] = "Модель техники для продажи обновлена"
        return enriched

def delete_sales_equipment(item_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        _ensure_sales_equipment_table(client)
        client.delete(f"/sales_equipment?id=eq.{item_id}")
        return {"id": item_id, "message": "Модель удалена из базы техники для продажи"}

# ==================== NUMERIC & QUANTITY HELPERS ====================

def _to_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        if isinstance(v, str):
            v = v.replace(",", ".").strip()
            if not v:
                return default
        return float(v)
    except (ValueError, TypeError):
        return default

def _norm_qty(v: Any, default: float = 0.0) -> Any:
    val = round(_to_float(v, default), 2)
    return int(val) if val.is_integer() else val

# ==================== PARTS & WAREHOUSE ====================

PART_WAREHOUSE_LABELS: Dict[str, str] = {
    "main": "Оснавной",
    "showcase": "Витрина",
    "dealer1": "Дилер 1",
}

def normalize_part_warehouse(wh: Any) -> str:
    s = str(wh or "").strip().lower()
    if s in ("showcase", "витрина"):
        return "showcase"
    if s in ("dealer1", "дилер 1", "дилер1", "dealer_1"):
        return "dealer1"
    return "main"

def get_part_warehouse_label(wh: Any) -> str:
    return PART_WAREHOUSE_LABELS.get(normalize_part_warehouse(wh), "Оснавной")

def parse_part_location(raw_location: Any, total_quantity: Any = 0.0) -> tuple[str, Dict[str, Any]]:
    raw_str = str(raw_location or "").strip()
    total_q = _to_float(total_quantity, 0.0)
    stocks: Dict[str, Any] = {"main": _norm_qty(total_q, 0.0), "showcase": 0, "dealer1": 0}
    m = re.search(r'\[WH_STOCKS:(\{.*?\})\]', raw_str, flags=re.DOTALL)
    if m:
        try:
            parsed = json.loads(m.group(1))
            if isinstance(parsed, dict):
                q_main = max(0.0, _to_float(parsed.get("main"), 0.0))
                q_show = max(0.0, _to_float(parsed.get("showcase"), 0.0))
                q_deal = max(0.0, _to_float(parsed.get("dealer1"), 0.0))
                stocks = {
                    "main": _norm_qty(q_main, 0.0),
                    "showcase": _norm_qty(q_show, 0.0),
                    "dealer1": _norm_qty(q_deal, 0.0),
                }
        except Exception:
            pass
    clean_loc = re.sub(r'\[WH_STOCKS:\{.*?\}\]', '', raw_str, flags=re.DOTALL).strip()
    return clean_loc, stocks

def serialize_part_location(
    location: str,
    warehouse_stocks: Optional[Dict[str, Any]] = None,
    qty_main: Any = None,
    qty_showcase: Any = None,
    qty_dealer1: Any = None,
    total_quantity: Any = None,
    default_warehouse: str = "main",
) -> tuple[str, Dict[str, Any], Any]:
    clean_loc = re.sub(r'\[WH_STOCKS:\{.*?\}\]', '', str(location or ""), flags=re.DOTALL).strip()
    wh_dict = warehouse_stocks if isinstance(warehouse_stocks, dict) else {}
    has_explicit_wh = (
        qty_main is not None or qty_showcase is not None or qty_dealer1 is not None or bool(wh_dict)
    )
    if has_explicit_wh:
        q_main = max(0.0, _to_float(qty_main if qty_main is not None else wh_dict.get("main"), 0.0))
        q_show = max(0.0, _to_float(qty_showcase if qty_showcase is not None else wh_dict.get("showcase"), 0.0))
        q_deal = max(0.0, _to_float(qty_dealer1 if qty_dealer1 is not None else wh_dict.get("dealer1"), 0.0))
    else:
        tot = max(0.0, _to_float(total_quantity, 0.0))
        target_wh = normalize_part_warehouse(default_warehouse)
        q_main = tot if target_wh == "main" else 0.0
        q_show = tot if target_wh == "showcase" else 0.0
        q_deal = tot if target_wh == "dealer1" else 0.0

    stocks = {
        "main": _norm_qty(q_main, 0.0),
        "showcase": _norm_qty(q_show, 0.0),
        "dealer1": _norm_qty(q_deal, 0.0),
    }
    computed_total = _norm_qty(q_main + q_show + q_deal, 0.0)
    tag = f"[WH_STOCKS:{json.dumps(stocks, ensure_ascii=False)}]"
    serialized_loc = f"{clean_loc}\n{tag}".strip() if clean_loc else tag
    return serialized_loc, stocks, computed_total

def _enrich_part_row(row: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(row)
    raw_loc = out.get("location") or ""
    raw_qty = _norm_qty(out.get("quantity"), 0.0)
    clean_loc, stocks = parse_part_location(raw_loc, raw_qty)
    sum_wh = _norm_qty(_to_float(stocks["main"]) + _to_float(stocks["showcase"]) + _to_float(stocks["dealer1"]), 0.0)
    if float(raw_qty) != float(sum_wh) and "[WH_STOCKS:" not in str(raw_loc):
        stocks["main"] = raw_qty
        sum_wh = raw_qty
    out["location"] = clean_loc
    out["warehouse_stocks"] = stocks
    out["qty_main"] = stocks["main"]
    out["qty_showcase"] = stocks["showcase"]
    out["qty_dealer1"] = stocks["dealer1"]
    out["quantity"] = sum_wh
    out["min_threshold"] = _norm_qty(out.get("min_threshold"), 2.0)
    return out

def list_parts(q: Optional[str] = None, low_stock: bool = False, category: Optional[str] = None) -> List[Dict[str, Any]]:
    if not DATABASE_READY:
        return []
    with get_database_client() as client:
        params = {"select": "*", "order": "id.desc"}
        if category and category != "all":
            params["category"] = f"eq.{category}"
        if q:
            term = q.strip()
            params["or"] = f"(sku.ilike.*{term}*,name.ilike.*{term}*,category.ilike.*{term}*,location.ilike.*{term}*)"

        r = client.get("/parts", params=params)
        if r.status_code != 200:
            return []
        parts = [_enrich_part_row(p) for p in (r.json() or [])]
        if low_stock:
            parts = [p for p in parts if _to_float(p.get("quantity"), 0.0) <= _to_float(p.get("min_threshold"), 2.0)]
        return parts

def create_part(part_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        # Check SKU uniqueness
        sku = part_data["sku"].strip()
        chk = client.get("/parts", params={"sku": f"eq.{sku}"}).json()
        if chk:
            raise ValueError(f"Запчасть с артикулом {sku} уже существует!")

        next_id = get_next_id(client, "parts")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        raw_qty = _norm_qty(part_data.get("quantity"), 0.0)
        min_th = _norm_qty(part_data.get("min_threshold"), 2.0)
        serialized_loc, stocks, qty = serialize_part_location(
            location=part_data.get("location") or "",
            warehouse_stocks=part_data.get("warehouse_stocks"),
            qty_main=part_data.get("qty_main"),
            qty_showcase=part_data.get("qty_showcase"),
            qty_dealer1=part_data.get("qty_dealer1"),
            total_quantity=raw_qty,
            default_warehouse=part_data.get("warehouse") or "main",
        )
        payload = {
            "id": next_id,
            "sku": sku,
            "name": part_data["name"].strip(),
            "category": (part_data.get("category") or "Запчасти").strip(),
            "quantity": qty,
            "min_threshold": min_th,
            "purchase_price": float(part_data.get("purchase_price") or 0.0),
            "selling_price": float(part_data.get("selling_price") or 0.0),
            "location": serialized_loc,
            "created_at": now_str
        }
        r = client.post("/parts", json=payload)
        if r.status_code not in (200, 201):
            raise Exception(r.text)

        if float(qty) > 0:
            wh_parts = [f"{PART_WAREHOUSE_LABELS[k]}: {v}" for k, v in stocks.items() if float(v) > 0]
            wh_summary = f" ({', '.join(wh_parts)})" if wh_parts else ""
            sm_id = get_next_id(client, "stock_movements")
            client.post("/stock_movements", json={
                "id": sm_id,
                "part_id": next_id,
                "type": "incoming",
                "quantity": qty,
                "comment": f"Начальный остаток при создании карточки{wh_summary}",
                "created_at": now_str
            })

        res = r.json()
        item = res[0] if isinstance(res, list) else res
        enriched = _enrich_part_row(item)
        enriched["message"] = "Запчасть добавлена на склад"
        return enriched

def _get_part_with_client(client: LocalDatabaseClient, part_id: int) -> Dict[str, Any]:
    r = client.get("/parts", params={"id": f"eq.{part_id}"})
    rows = r.json()
    if not rows:
        raise KeyError("Запчасть не найдена")
    return _enrich_part_row(rows[0])

def get_part(part_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        return _get_part_with_client(client, part_id)

def get_part_sales_history(part_id: int) -> Dict[str, Any]:
    """On-demand lazy sales history & statistics for a single spare part (zero impact on list_parts)."""
    with get_database_client() as client:
        part = _get_part_with_client(client, int(part_id))
        unit_str = "л" if str(part.get("category") or "").strip() == "Масла и техжидкости" else "шт."

        dp_r = client.get("/deal_parts", params={"part_id": f"eq.{int(part_id)}", "order": "id.desc"})
        dp_rows = dp_r.json() if dp_r.status_code == 200 else []

        deal_ids = sorted({int(r["deal_id"]) for r in dp_rows if r.get("deal_id") is not None})
        deals_by_id: Dict[int, Dict[str, Any]] = {}
        if deal_ids:
            ids_csv = ",".join(str(x) for x in deal_ids)
            dl_r = client.get(
                "/deals",
                params={"id": f"in.({ids_csv})", "select": "*,clients(name,company,phone)"},
            )
            if dl_r.status_code == 200:
                for d in dl_r.json() or []:
                    if d.get("id") is not None:
                        deals_by_id[int(d["id"])] = d

        sm_r = client.get(
            "/stock_movements",
            params={"part_id": f"eq.{int(part_id)}", "order": "id.desc", "limit": "150"},
        )
        raw_movements = sm_r.json() if sm_r.status_code == 200 else []

        wh_by_dp: Dict[int, str] = {}
        wh_by_deal: Dict[int, str] = {}
        total_incoming_qty = 0.0
        total_outgoing_qty = 0.0
        movements_out: List[Dict[str, Any]] = []

        for mv in raw_movements:
            comm = str(mv.get("comment") or "")
            wh_key = _extract_warehouse_from_movement_comment(comm)
            wh_label = get_part_warehouse_label(wh_key)
            m_dp = re.search(r'\[DP:(\d+)\]', comm)
            if m_dp:
                dp_k = int(m_dp.group(1))
                if dp_k not in wh_by_dp:
                    wh_by_dp[dp_k] = wh_key
            mv_did = mv.get("deal_id")
            if mv_did is not None and int(mv_did) not in wh_by_deal:
                wh_by_deal[int(mv_did)] = wh_key

            q_val = _norm_qty(mv.get("quantity"), 0.0)
            m_type = str(mv.get("type") or "outgoing").strip().lower()
            if m_type == "incoming":
                total_incoming_qty += float(q_val)
            else:
                total_outgoing_qty += float(q_val)

            clean_comm = re.sub(r'\[DP:\d+\]\s*', '', comm).strip()
            movements_out.append({
                "id": mv.get("id"),
                "type": m_type,
                "quantity": q_val,
                "deal_id": mv_did,
                "warehouse": wh_key,
                "warehouse_label": wh_label,
                "comment": clean_comm,
                "created_at": str(mv.get("created_at") or ""),
            })

        sales_history: List[Dict[str, Any]] = []
        total_sold_qty = 0.0
        total_revenue = 0.0
        total_cost = 0.0
        unique_valid_deals = set()
        last_sold_at = ""

        for dp in dp_rows:
            dp_id = int(dp["id"]) if dp.get("id") is not None else 0
            did = int(dp["deal_id"]) if dp.get("deal_id") is not None else 0
            deal = deals_by_id.get(did) or {}
            raw_desc = deal.get("description") or ""
            _, dtype, _, outcome = parse_deal_description(raw_desc, deal.get("title") or "")
            stage = str(deal.get("stage") or "").strip().lower()
            is_cancelled = (stage == "cancelled" or outcome == "failed")

            qty = _norm_qty(dp.get("quantity"), 0.0)
            s_price = round(_to_float(dp.get("selling_price"), 0.0), 2)
            p_price = round(_to_float(dp.get("purchase_price"), 0.0), 2)
            line_total = round(float(qty) * s_price, 2)
            line_cost = round(float(qty) * p_price, 2)
            line_profit = round(line_total - line_cost, 2)

            cl = deal.get("clients") or {}
            wh_key = wh_by_dp.get(dp_id) or wh_by_deal.get(did) or "main"
            date_str = str(deal.get("completed_at") or deal.get("created_at") or "")

            if not is_cancelled:
                total_sold_qty += float(qty)
                total_revenue += line_total
                total_cost += line_cost
                if did > 0:
                    unique_valid_deals.add(did)
                if date_str and (not last_sold_at or date_str > last_sold_at):
                    last_sold_at = date_str

            sales_history.append({
                "deal_part_id": dp_id,
                "deal_id": did,
                "deal_title": str(deal.get("title") or f"Сделка #{did}"),
                "deal_type": dtype,
                "stage": stage,
                "is_cancelled": is_cancelled,
                "client_name": str(cl.get("name") or ""),
                "client_company": str(cl.get("company") or ""),
                "responsible": str(deal.get("responsible") or ""),
                "warehouse": wh_key,
                "warehouse_label": get_part_warehouse_label(wh_key),
                "quantity": qty,
                "selling_price": s_price,
                "purchase_price": p_price,
                "line_total": line_total,
                "line_profit": line_profit,
                "date": date_str,
            })

        sales_history.sort(key=lambda x: (x.get("date") or "", int(x.get("deal_part_id") or 0)), reverse=True)
        total_profit = round(total_revenue - total_cost, 2)
        margin_pct = round((total_profit / total_revenue) * 100.0, 1) if total_revenue > 0 else 0.0
        avg_price = round(total_revenue / total_sold_qty, 2) if total_sold_qty > 0 else round(_to_float(part.get("selling_price"), 0.0), 2)

        return {
            "part": part,
            "unit": unit_str,
            "stats": {
                "total_sold_qty": _norm_qty(total_sold_qty, 0.0),
                "total_sales_revenue": round(total_revenue, 2),
                "total_sales_cost": round(total_cost, 2),
                "total_profit": total_profit,
                "margin_percent": margin_pct,
                "deals_count": len(unique_valid_deals),
                "avg_selling_price": avg_price,
                "last_sold_at": last_sold_at,
                "total_incoming_qty": _norm_qty(total_incoming_qty, 0.0),
                "total_outgoing_qty": _norm_qty(total_outgoing_qty, 0.0),
            },
            "sales_history": sales_history,
            "movements": movements_out[:100],
        }

def update_part(part_id: int, part_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        existing_r = client.get("/parts", params={"id": f"eq.{part_id}"})
        existing_row = existing_r.json()[0] if (existing_r.status_code == 200 and existing_r.json()) else {}
        old_enriched = _enrich_part_row(existing_row) if existing_row else {}
        old_stocks = old_enriched.get("warehouse_stocks") or {"main": 0, "showcase": 0, "dealer1": 0}

        has_wh_inputs = (
            part_data.get("warehouse_stocks") is not None
            or part_data.get("qty_main") is not None
            or part_data.get("qty_showcase") is not None
            or part_data.get("qty_dealer1") is not None
        )
        raw_loc_in = part_data.get("location") if "location" in part_data and part_data.get("location") is not None else (old_enriched.get("location") or "")
        if has_wh_inputs:
            serialized_loc, stocks, total_qty = serialize_part_location(
                location=raw_loc_in,
                warehouse_stocks=part_data.get("warehouse_stocks"),
                qty_main=part_data.get("qty_main"),
                qty_showcase=part_data.get("qty_showcase"),
                qty_dealer1=part_data.get("qty_dealer1"),
            )
        elif "quantity" in part_data and part_data.get("quantity") is not None:
            new_tot = _norm_qty(part_data.get("quantity"), 0.0)
            other_sum = _to_float(old_stocks.get("showcase"), 0.0) + _to_float(old_stocks.get("dealer1"), 0.0)
            new_main = max(0.0, float(new_tot) - other_sum)
            serialized_loc, stocks, total_qty = serialize_part_location(
                location=raw_loc_in,
                qty_main=new_main,
                qty_showcase=old_stocks.get("showcase", 0),
                qty_dealer1=old_stocks.get("dealer1", 0),
            )
        else:
            serialized_loc, stocks, total_qty = serialize_part_location(
                location=raw_loc_in,
                warehouse_stocks=old_stocks,
            )

        payload: Dict[str, Any] = {
            "sku": part_data["sku"].strip(),
            "name": part_data["name"].strip(),
            "category": (part_data.get("category") or "Запчасти").strip(),
            "quantity": total_qty,
            "min_threshold": _norm_qty(part_data.get("min_threshold"), 2.0),
            "purchase_price": float(part_data.get("purchase_price") or 0.0),
            "selling_price": float(part_data.get("selling_price") or 0.0),
            "location": serialized_loc,
        }
        r = client.patch(f"/parts?id=eq.{part_id}", json=payload)
        if r.status_code not in (200, 204):
            payload["id"] = part_id
            payload["created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            client.post("/parts", json=payload, headers={"Prefer": "resolution=merge-duplicates"})
        enriched = _enrich_part_row({"id": part_id, **payload})
        enriched["message"] = "Карточка запчасти обновлена"
        return enriched

def adjust_part_stock(part_id: int, quantity_change: float, comment: str, warehouse: Optional[str] = "main") -> Dict[str, Any]:
    with get_database_client() as client:
        p = _get_part_with_client(client, part_id)
        unit_str = "л" if str(p.get("category") or "").strip() == "Масла и техжидкости" else "шт."
        wh = normalize_part_warehouse(warehouse)
        wh_label = get_part_warehouse_label(wh)
        stocks = dict(p.get("warehouse_stocks") or {"main": p.get("quantity", 0), "showcase": 0, "dealer1": 0})
        cur_wh_qty = _to_float(stocks.get(wh), 0.0)
        change_val = _to_float(quantity_change, 0.0)
        new_wh_qty = _norm_qty(cur_wh_qty + change_val, 0.0)
        if float(new_wh_qty) < 0:
            raise ValueError(f"Недостаточно остатка на складе «{wh_label}»! В наличии на этом складе: {_norm_qty(cur_wh_qty, 0.0)} {unit_str}")

        stocks[wh] = new_wh_qty
        serialized_loc, stocks, new_qty = serialize_part_location(
            location=p.get("location") or "",
            warehouse_stocks=stocks,
        )

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        client.patch(f"/parts?id=eq.{part_id}", json={"quantity": new_qty, "location": serialized_loc})

        sm_id = get_next_id(client, "stock_movements")
        m_type = "incoming" if change_val > 0 else "outgoing"
        clean_comment = (comment or "Корректировка остатка").strip()
        client.post("/stock_movements", json={
            "id": sm_id,
            "part_id": part_id,
            "type": m_type,
            "quantity": _norm_qty(abs(change_val), 0.0),
            "comment": f"[Склад: {wh_label}] {clean_comment}",
            "created_at": now_str
        })
        return {
            "id": part_id,
            "new_quantity": new_qty,
            "warehouse": wh,
            "warehouse_label": wh_label,
            "warehouse_stocks": stocks,
            "qty_main": stocks["main"],
            "qty_showcase": stocks["showcase"],
            "qty_dealer1": stocks["dealer1"],
            "message": f"Остаток на складе «{wh_label}» успешно изменен (текущий: {new_wh_qty} {unit_str}, всего: {new_qty} {unit_str})"
        }

def delete_part(part_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        client.delete(f"/parts?id=eq.{part_id}")
        return {"id": part_id, "message": "Запчасть удалена"}

def get_stock_movements(limit: int = 50) -> List[Dict[str, Any]]:
    with get_database_client() as client:
        r = client.get("/stock_movements", params={"select": "*,parts(sku,name)", "order": "id.desc", "limit": str(limit)})
        if r.status_code != 200:
            return []
        items = []
        for m in r.json():
            p = m.get("parts") or {}
            item = dict(m)
            item.pop("parts", None)
            item["part_name"] = p.get("name", "")
            item["part_sku"] = p.get("sku", "")
            items.append(item)
        return items

# ==================== DEALS & KANBAN ====================

def extract_deal_labor_cost(raw_description: str) -> float:
    if not raw_description:
        return 0.0
    m = re.search(r'\[LABOR_COST:(.*?)\]', raw_description, flags=re.DOTALL)
    if m:
        return round(_to_float(m.group(1).strip(), 0.0), 2)
    return 0.0

def extract_deal_sales_equipment(raw_description: str) -> tuple[Optional[int], str]:
    if not raw_description:
        return None, ""
    s_id: Optional[int] = None
    s_name = ""
    m_id = re.search(r'\[SALES_EQ_ID:(.*?)\]', raw_description, flags=re.DOTALL)
    if m_id:
        val = m_id.group(1).strip()
        if val.isdigit() and int(val) > 0:
            s_id = int(val)
    m_name = re.search(r'\[SALES_EQ_NAME:(.*?)\]', raw_description, flags=re.DOTALL)
    if m_name:
        s_name = m_name.group(1).strip()
    return s_id, s_name

def extract_deal_sales_extra(raw_description: str) -> Dict[str, Any]:
    """Extracts currency, discount, bank_name, and sales_items from deal description metadata."""
    currency = "AMD"
    discount = 0.0
    bank_name = ""
    sales_items: List[Dict[str, Any]] = []
    if not raw_description:
        return {"currency": currency, "discount": discount, "bank_name": bank_name, "sales_items": sales_items}

    m_curr = re.search(r'\[CURRENCY:(.*?)\]', raw_description, flags=re.DOTALL)
    if m_curr:
        c_val = m_curr.group(1).strip().upper()
        if c_val in ("AMD", "USD", "EUR"):
            currency = c_val

    m_disc = re.search(r'\[DISCOUNT:(.*?)\]', raw_description, flags=re.DOTALL)
    if m_disc:
        discount = round(_to_float(m_disc.group(1).strip(), 0.0), 2)

    m_bank = re.search(r'\[BANK_NAME:(.*?)\]', raw_description, flags=re.DOTALL)
    if m_bank:
        bank_name = m_bank.group(1).strip()

    m_items = re.search(r'\[SALES_ITEMS:(.*?)\](?=\s*(?:\[|$))', raw_description, flags=re.DOTALL)
    if not m_items:
        m_items = re.search(r'\[SALES_ITEMS:(\[.*?\])\]', raw_description, flags=re.DOTALL)
    if m_items:
        try:
            parsed = json.loads(m_items.group(1).strip())
            if isinstance(parsed, list):
                for it in parsed:
                    if isinstance(it, dict) and (it.get("name") or it.get("sales_equipment_id")):
                        sales_items.append({
                            "sales_equipment_id": int(it["sales_equipment_id"]) if it.get("sales_equipment_id") and str(it["sales_equipment_id"]).isdigit() else None,
                            "name": str(it.get("name") or "").strip(),
                            "category": normalize_sales_equipment_category(it.get("category")),
                            "quantity": _norm_qty(it.get("quantity"), 1.0),
                            "price": round(_to_float(it.get("price"), 0.0), 2),
                            "vat_rate": 0 if int(_to_float(it.get("vat_rate"), 20)) == 0 else 20,
                            "vat_mode": "added" if str(it.get("vat_mode") or "").strip().lower() == "added" else "included",
                        })
        except Exception:
            pass

    if not sales_items:
        s_id, s_name = extract_deal_sales_equipment(raw_description)
        if s_id or s_name:
            sales_items.append({
                "sales_equipment_id": s_id,
                "name": s_name or f"Техника #{s_id}",
                "category": "Строительная и коммунальная техника",
                "quantity": 1,
                "price": 0.0,
                "vat_rate": 20,
                "vat_mode": "included",
            })

    return {"currency": currency, "discount": discount, "bank_name": bank_name, "sales_items": sales_items}

def format_sales_items_summary(sales_items: List[Dict[str, Any]], fallback_name: str = "") -> str:
    if not sales_items:
        return fallback_name
    parts = []
    for it in sales_items:
        nm = (it.get("name") or "").strip()
        if not nm:
            continue
        qty = _norm_qty(it.get("quantity"), 1)
        if float(qty) != 1.0 or len(sales_items) > 1:
            parts.append(f"{nm} ({qty} ед.)")
        else:
            parts.append(nm)
    return ", ".join(parts) if parts else fallback_name

def serialize_deal_description(
    description: str,
    deal_type: str = "service",
    service_type: str = "service",
    closing_outcome: str = "success",
    labor_cost: Optional[float] = None,
    sales_equipment_id: Optional[int] = None,
    sales_equipment_name: Optional[str] = None,
    currency: Optional[str] = "AMD",
    discount: Optional[float] = None,
    sales_items: Optional[List[Dict[str, Any]]] = None,
    bank_name: Optional[str] = None,
) -> str:
    clean_desc = (description or "").strip()
    clean_desc = re.sub(r'\[DEAL_TYPE:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[SERVICE_TYPE:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[OUTCOME:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[LABOR_COST:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[SALES_EQ_ID:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[SALES_EQ_NAME:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[CURRENCY:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[DISCOUNT:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[BANK_NAME:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[SALES_ITEMS:\[.*?\]\]', '', clean_desc, flags=re.DOTALL).strip()
    tags = []
    dtype = (deal_type or "service").strip().lower()
    if dtype in ("parts_sale", "sales"):
        tags.append(f"[DEAL_TYPE:{dtype}]")
    stype = (service_type or "service").strip().lower()
    if stype in ("service", "pre_sale", "warranty"):
        tags.append(f"[SERVICE_TYPE:{stype}]")
    outcome = (closing_outcome or "success").strip().lower()
    if outcome in ("success", "failed"):
        tags.append(f"[OUTCOME:{outcome}]")
    if labor_cost is not None and _to_float(labor_cost, 0.0) > 0:
        tags.append(f"[LABOR_COST:{round(_to_float(labor_cost, 0.0), 2)}]")
    curr_clean = (currency or "AMD").strip().upper()
    if curr_clean in ("AMD", "USD", "EUR") and (dtype == "sales" or curr_clean != "AMD"):
        tags.append(f"[CURRENCY:{curr_clean}]")
    if discount is not None and _to_float(discount, 0.0) > 0:
        tags.append(f"[DISCOUNT:{round(_to_float(discount, 0.0), 2)}]")
    if bank_name and str(bank_name).strip():
        tags.append(f"[BANK_NAME:{str(bank_name).strip()}]")
    if sales_items and isinstance(sales_items, list):
        clean_items = []
        for it in sales_items:
            if isinstance(it, dict) and (it.get("name") or it.get("sales_equipment_id")):
                clean_items.append({
                    "sales_equipment_id": int(it["sales_equipment_id"]) if it.get("sales_equipment_id") and str(it["sales_equipment_id"]).isdigit() else None,
                    "name": str(it.get("name") or "").strip(),
                    "category": normalize_sales_equipment_category(it.get("category")),
                    "quantity": _norm_qty(it.get("quantity"), 1.0),
                    "price": round(_to_float(it.get("price"), 0.0), 2),
                    "vat_rate": 0 if int(_to_float(it.get("vat_rate"), 20)) == 0 else 20,
                    "vat_mode": "added" if str(it.get("vat_mode") or "").strip().lower() == "added" else "included",
                })
        if clean_items:
            if not sales_equipment_id and clean_items[0].get("sales_equipment_id"):
                sales_equipment_id = clean_items[0]["sales_equipment_id"]
            if not sales_equipment_name:
                sales_equipment_name = format_sales_items_summary(clean_items)
            tags.append(f"[SALES_ITEMS:{json.dumps(clean_items, ensure_ascii=False)}]")
    if sales_equipment_id and int(sales_equipment_id) > 0:
        tags.append(f"[SALES_EQ_ID:{int(sales_equipment_id)}]")
    if sales_equipment_name and str(sales_equipment_name).strip():
        tags.append(f"[SALES_EQ_NAME:{str(sales_equipment_name).strip()}]")
    if tags:
        tag_str = "\n".join(tags)
        return f"{clean_desc}\n{tag_str}".strip() if clean_desc else tag_str
    return clean_desc

def parse_deal_description(raw_description: str, title: str = "") -> tuple[str, str, str, str]:
    deal_type = "service"
    service_type = "service"
    closing_outcome = "success"
    clean_desc = (raw_description or "").strip()

    if not clean_desc:
        if title and any(term in title.lower() for term in ("продажа запчаст", "продажа з/ч", "заказ запчаст", "реализация з/ч", "отгрузка з/ч")):
            deal_type = "parts_sale"
        elif title and any(term in title.lower() for term in ("продажа спецтехники", "продажа техники", "отдел продаж")):
            deal_type = "sales"
        return "", deal_type, service_type, closing_outcome

    m_dtype = re.search(r'\[DEAL_TYPE:(.*?)\]', clean_desc, flags=re.DOTALL)
    if m_dtype:
        deal_type = m_dtype.group(1).strip().lower()
        clean_desc = re.sub(r'\[DEAL_TYPE:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    elif title and any(term in title.lower() for term in ("продажа запчаст", "продажа з/ч", "заказ запчаст", "реализация з/ч", "отгрузка з/ч")):
        deal_type = "parts_sale"
    elif title and any(term in title.lower() for term in ("продажа спецтехники", "продажа техники", "отдел продаж")):
        deal_type = "sales"

    m_stype = re.search(r'\[SERVICE_TYPE:(.*?)\]', clean_desc, flags=re.DOTALL)
    if m_stype:
        service_type = m_stype.group(1).strip().lower()
        clean_desc = re.sub(r'\[SERVICE_TYPE:.*?\]', '', clean_desc, flags=re.DOTALL).strip()

    m_outcome = re.search(r'\[OUTCOME:(.*?)\]', clean_desc, flags=re.DOTALL)
    if m_outcome:
        closing_outcome = m_outcome.group(1).strip().lower()
        clean_desc = re.sub(r'\[OUTCOME:.*?\]', '', clean_desc, flags=re.DOTALL).strip()

    clean_desc = re.sub(r'\[LABOR_COST:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[SALES_EQ_ID:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[SALES_EQ_NAME:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[CURRENCY:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[DISCOUNT:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[BANK_NAME:.*?\]', '', clean_desc, flags=re.DOTALL).strip()
    clean_desc = re.sub(r'\[SALES_ITEMS:\[.*?\]\]', '', clean_desc, flags=re.DOTALL).strip()

    return clean_desc, deal_type, service_type, closing_outcome

def list_deals(stage: Optional[str] = None, q: Optional[str] = None, deal_type: Optional[str] = None) -> List[Dict[str, Any]]:
    if not DATABASE_READY:
        return []
    with get_database_client() as client:
        params = {
            "select": "*,clients(name,company,phone,notes),equipment(name,serial_vin)",
            "order": "id.desc"
        }
        if stage and stage != "all":
            params["stage"] = f"eq.{stage}"
        if q:
            term = q.strip()
            params["or"] = f"(title.ilike.*{term}*,responsible.ilike.*{term}*)"

        r = client.get("/deals", params=params)
        if r.status_code != 200:
            return []

        parts_by_deal: Dict[int, Any] = {}
        parts_selling_by_deal: Dict[int, float] = {}
        conn = getattr(client, "connection", None)
        if conn is not None:
            try:
                agg_cur = conn.execute(
                    "SELECT deal_id, COALESCE(SUM(quantity), 0) AS total_qty, "
                    "COALESCE(SUM(quantity * selling_price), 0) AS total_selling "
                    "FROM public.deal_parts WHERE deal_id IS NOT NULL GROUP BY deal_id"
                )
                for row in agg_cur.fetchall():
                    rd = client._row_dict(row, agg_cur.description)
                    did = int(rd["deal_id"])
                    parts_by_deal[did] = _norm_qty(rd.get("total_qty"), 0.0)
                    parts_selling_by_deal[did] = round(_to_float(rd.get("total_selling"), 0.0), 2)
            except Exception:
                conn = None
        if conn is None:
            parts_response = client.get("/deal_parts", params={"select": "deal_id,quantity,selling_price"})
            if parts_response.status_code != 200:
                raise RuntimeError(f"Не удалось загрузить запчасти нарядов: {parts_response.text}")
            for part_row in parts_response.json() or []:
                deal_id = part_row.get("deal_id")
                if deal_id is None:
                    continue
                quantity = _norm_qty(part_row.get("quantity"), 0.0)
                selling_price = round(_to_float(part_row.get("selling_price"), 0.0), 2)
                parts_by_deal[int(deal_id)] = _norm_qty(_to_float(parts_by_deal.get(int(deal_id), 0)) + float(quantity), 0.0)
                parts_selling_by_deal[int(deal_id)] = round(
                    parts_selling_by_deal.get(int(deal_id), 0.0) + quantity * selling_price, 2
                )

        deals = []
        for d in r.json():
            cl = d.get("clients") or {}
            eq = d.get("equipment") or {}
            item = dict(d)
            item.pop("clients", None)
            item.pop("equipment", None)
            raw_d_desc = d.get("description") or ""
            clean_desc, dtype, stype, outcome = parse_deal_description(raw_d_desc, d.get("title") or "")
            if deal_type and deal_type != "all" and dtype != deal_type:
                continue
            item["description"] = clean_desc
            item["deal_type"] = dtype
            item["service_type"] = stype
            s_eq_id, s_eq_name = extract_deal_sales_equipment(raw_d_desc)
            sales_extra = extract_deal_sales_extra(raw_d_desc)
            summary_name = format_sales_items_summary(sales_extra["sales_items"], s_eq_name)
            item["closing_outcome"] = outcome
            item["labor_cost"] = extract_deal_labor_cost(raw_d_desc)
            item["sales_equipment_id"] = s_eq_id
            item["sales_equipment_name"] = summary_name
            item["currency"] = sales_extra["currency"]
            item["discount"] = sales_extra["discount"]
            item["bank_name"] = sales_extra["bank_name"]
            item["sales_items"] = sales_extra["sales_items"]
            _, eq_plate = parse_equipment_notes(eq.get("notes") or "")
            cl_contacts_meta = extract_client_contacts_data(cl.get("notes") or "")
            item["client_name"] = cl.get("name", "")
            item["client_company"] = cl.get("company", "")
            item["client_phone"] = cl.get("phone", "")
            item["client_priority_category"] = cl_contacts_meta["priority_category"]
            item["equipment_name"] = summary_name if (dtype == "sales" and summary_name) else eq.get("name", "")
            item["equipment_vin"] = eq.get("serial_vin", "")
            item["equipment_license_plate"] = eq_plate
            item["parts_count"] = parts_by_deal.get(int(d["id"]), 0)
            item["parts_selling_total"] = parts_selling_by_deal.get(int(d["id"]), 0.0)
            deals.append(item)
        return deals

def create_deal(deal_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        next_id = get_next_id(client, "deals")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        stage = deal_data.get("stage", "new")
        completed_at = now_str if stage in ("ready", "completed") else None

        client_id = deal_data.get("client_id") if deal_data.get("client_id") and deal_data.get("client_id") > 0 else None
        eq_id = deal_data.get("equipment_id") if deal_data.get("equipment_id") and deal_data.get("equipment_id") > 0 else None
        deal_type = (deal_data.get("deal_type") or "service").strip().lower()
        service_type = (deal_data.get("service_type") or "service").strip().lower()
        closing_outcome = (deal_data.get("closing_outcome") or "success").strip().lower()
        labor_cost = round(_to_float(deal_data.get("labor_cost"), 0.0), 2)
        sales_items = deal_data.get("sales_items") if isinstance(deal_data.get("sales_items"), list) else []
        currency = (deal_data.get("currency") or "AMD").strip().upper()
        if currency not in ("AMD", "USD", "EUR"):
            currency = "AMD"
        discount = round(_to_float(deal_data.get("discount"), 0.0), 2)
        bank_name = (deal_data.get("bank_name") or "").strip()
        custom_created_at = (deal_data.get("created_at") or "").strip()
        created_at_val = custom_created_at if custom_created_at else now_str
        sales_eq_id = int(deal_data["sales_equipment_id"]) if deal_data.get("sales_equipment_id") and int(deal_data.get("sales_equipment_id") or 0) > 0 else None
        sales_eq_name = (deal_data.get("sales_equipment_name") or "").strip()
        if sales_items:
            if not sales_eq_id and sales_items[0].get("sales_equipment_id"):
                sales_eq_id = int(sales_items[0]["sales_equipment_id"])
            sales_eq_name = format_sales_items_summary(sales_items, sales_eq_name)
        elif sales_eq_id and not sales_eq_name:
            try:
                se_row = get_sales_equipment(sales_eq_id)
                sales_eq_name = se_row.get("name", "")
            except Exception:
                pass
        serialized_desc = serialize_deal_description(
            deal_data.get("description") or "",
            deal_type=deal_type,
            service_type=service_type,
            closing_outcome=closing_outcome,
            labor_cost=labor_cost,
            sales_equipment_id=sales_eq_id,
            sales_equipment_name=sales_eq_name,
            currency=currency,
            discount=discount,
            sales_items=sales_items,
            bank_name=bank_name,
        )

        payload = {
            "id": next_id,
            "title": deal_data["title"].strip(),
            "client_id": client_id,
            "equipment_id": eq_id,
            "stage": stage,
            "amount": float(deal_data.get("amount") or 0.0),
            "cost": float(deal_data.get("cost") or 0.0),
            "priority": deal_data.get("priority", "normal"),
            "responsible": deal_data.get("responsible", "Мастер-приемщик"),
            "description": serialized_desc,
            "deadline": deal_data.get("deadline") or None,
            "created_at": created_at_val,
            "completed_at": completed_at
        }
        r = client.post("/deals", json=payload)
        if r.status_code not in (200, 201):
            raise Exception(r.text)

        # Populate names
        cl_name = ""
        cl_comp = ""
        cl_phone = ""
        cl_prio_cat = "standard"
        if client_id:
            cr = client.get("/clients", params={"id": f"eq.{client_id}"}).json()
            if cr:
                cl_name = cr[0].get("name", "")
                cl_comp = cr[0].get("company", "")
                cl_phone = cr[0].get("phone", "")
                cl_prio_cat = extract_client_contacts_data(cr[0].get("notes") or "")["priority_category"]

        eq_name = ""
        eq_vin = ""
        eq_plate = ""
        if eq_id:
            er = client.get("/equipment", params={"id": f"eq.{eq_id}"}).json()
            if er:
                eq_name = er[0].get("name", "")
                eq_vin = er[0].get("serial_vin", "")
                _, eq_plate = parse_equipment_notes(er[0].get("notes") or "")

        return {
            **payload,
            "description": (deal_data.get("description") or "").strip(),
            "deal_type": deal_type,
            "service_type": service_type,
            "closing_outcome": closing_outcome,
            "labor_cost": labor_cost,
            "sales_equipment_id": sales_eq_id,
            "sales_equipment_name": sales_eq_name,
            "currency": currency,
            "discount": discount,
            "bank_name": bank_name,
            "sales_items": sales_items,
            "client_name": cl_name,
            "client_company": cl_comp,
            "client_phone": cl_phone,
            "client_priority_category": cl_prio_cat,
            "equipment_name": sales_eq_name if (deal_type == "sales" and sales_eq_name) else eq_name,
            "equipment_vin": eq_vin,
            "equipment_license_plate": eq_plate,
            "parts_count": 0,
            "parts_selling_total": 0.0,
            "message": "Сделка/наряд успешно создан"
        }

def get_deal(deal_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        r = client.get("/deals", params={"id": f"eq.{deal_id}", "select": "*,clients(name,company,phone,email,notes),equipment(name,serial_vin,operating_hours,notes)"})
        rows = r.json()
        if not rows:
            raise KeyError("Сделка не найдена")
        d = rows[0]
        cl = d.get("clients") or {}
        eq = d.get("equipment") or {}
        d.pop("clients", None)
        d.pop("equipment", None)
        raw_d_desc = d.get("description") or ""
        clean_desc, dtype, stype, outcome = parse_deal_description(raw_d_desc, d.get("title") or "")
        d["description"] = clean_desc
        d["deal_type"] = dtype
        d["service_type"] = stype
        s_eq_id, s_eq_name = extract_deal_sales_equipment(raw_d_desc)
        sales_extra = extract_deal_sales_extra(raw_d_desc)
        summary_name = format_sales_items_summary(sales_extra["sales_items"], s_eq_name)
        d["closing_outcome"] = outcome
        d["labor_cost"] = extract_deal_labor_cost(raw_d_desc)
        d["sales_equipment_id"] = s_eq_id
        d["sales_equipment_name"] = summary_name
        d["currency"] = sales_extra["currency"]
        d["discount"] = sales_extra["discount"]
        d["bank_name"] = sales_extra["bank_name"]
        d["sales_items"] = sales_extra["sales_items"]
        d["client_name"] = cl.get("name", "")
        d["client_company"] = cl.get("company", "")
        d["client_phone"] = cl.get("phone", "")
        d["client_email"] = cl.get("email", "")
        d["client_priority_category"] = extract_client_contacts_data(cl.get("notes") or "")["priority_category"]
        _, eq_plate = parse_equipment_notes(eq.get("notes") or "")
        d["equipment_name"] = s_eq_name if (dtype == "sales" and s_eq_name) else eq.get("name", "")
        d["equipment_vin"] = eq.get("serial_vin", "")
        d["equipment_license_plate"] = eq_plate
        d["equipment_hours"] = eq.get("operating_hours", "")

        parts_list = _get_deal_attached_parts(client, int(deal_id))
        d["parts"] = parts_list
        d["parts_count"] = _norm_qty(sum(p["quantity"] for p in parts_list), 0.0)
        d["parts_selling_total"] = round(float(sum(p["quantity"] * p["selling_price"] for p in parts_list)), 2)
        return d

def update_deal_stage(deal_id: int, stage: str, closing_outcome: Optional[str] = None) -> Dict[str, Any]:
    with get_database_client() as client:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        patch_payload: Dict[str, Any] = {"stage": stage}
        if stage in ("ready", "completed", "cancelled", "paid", "issued"):
            patch_payload["completed_at"] = now_str
        elif stage not in ("invoiced",):
            patch_payload["completed_at"] = None
        if closing_outcome in ("success", "failed"):
            existing_r = client.get("/deals", params={"id": f"eq.{deal_id}", "select": "description,title"})
            if existing_r.status_code == 200 and existing_r.json():
                row = existing_r.json()[0]
                raw_desc = row.get("description") or ""
                old_desc, old_dtype, old_stype, _ = parse_deal_description(raw_desc, row.get("title") or "")
                old_labor = extract_deal_labor_cost(raw_desc)
                old_s_id, old_s_name = extract_deal_sales_equipment(raw_desc)
                old_extra = extract_deal_sales_extra(raw_desc)
                patch_payload["description"] = serialize_deal_description(
                    old_desc,
                    deal_type=old_dtype,
                    service_type=old_stype,
                    closing_outcome=closing_outcome,
                    labor_cost=old_labor,
                    sales_equipment_id=old_s_id,
                    sales_equipment_name=old_s_name,
                    currency=old_extra["currency"],
                    discount=old_extra["discount"],
                    sales_items=old_extra["sales_items"],
                    bank_name=old_extra["bank_name"],
                )
        client.patch(f"/deals?id=eq.{deal_id}", json=patch_payload)
        return {
            "id": deal_id,
            "stage": stage,
            "closing_outcome": closing_outcome,
            "completed_at": patch_payload.get("completed_at"),
            "message": "Статус наряда успешно изменен"
        }

def update_deal(deal_id: int, deal_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        stage = deal_data.get("stage", "new")
        completed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if stage in ("ready", "completed") else None
        client_id = deal_data.get("client_id") if deal_data.get("client_id") and deal_data.get("client_id") > 0 else None
        eq_id = deal_data.get("equipment_id") if deal_data.get("equipment_id") and deal_data.get("equipment_id") > 0 else None

        existing_r = client.get("/deals", params={"id": f"eq.{deal_id}", "select": "description,title,completed_at,created_at"})
        existing_desc = ""
        existing_title = ""
        existing_completed_at = None
        existing_created_at = None
        if existing_r.status_code == 200 and existing_r.json():
            row = existing_r.json()[0]
            existing_desc = row.get("description") or ""
            existing_title = row.get("title") or ""
            existing_completed_at = row.get("completed_at")
            existing_created_at = row.get("created_at")
        old_desc, old_dtype, old_stype, old_outcome = parse_deal_description(existing_desc, existing_title)
        old_labor_cost = extract_deal_labor_cost(existing_desc)
        old_s_eq_id, old_s_eq_name = extract_deal_sales_equipment(existing_desc)
        old_extra = extract_deal_sales_extra(existing_desc)
        new_dtype = (deal_data.get("deal_type") or old_dtype or "service").strip().lower()
        new_stype = (deal_data.get("service_type") or old_stype or "service").strip().lower()
        new_outcome = (deal_data.get("closing_outcome") or old_outcome or "success").strip().lower()
        new_labor_cost = round(_to_float(deal_data.get("labor_cost"), old_labor_cost), 2) if "labor_cost" in deal_data and deal_data["labor_cost"] is not None else old_labor_cost
        new_currency = (deal_data.get("currency") or old_extra["currency"] or "AMD").strip().upper()
        if new_currency not in ("AMD", "USD", "EUR"):
            new_currency = "AMD"
        new_discount = round(_to_float(deal_data.get("discount"), old_extra["discount"]), 2) if "discount" in deal_data and deal_data["discount"] is not None else old_extra["discount"]
        new_bank_name = str(deal_data.get("bank_name") or "").strip() if "bank_name" in deal_data and deal_data["bank_name"] is not None else old_extra["bank_name"]
        new_sales_items = deal_data.get("sales_items") if "sales_items" in deal_data and isinstance(deal_data.get("sales_items"), list) else old_extra["sales_items"]
        if "sales_equipment_id" in deal_data:
            new_s_eq_id = int(deal_data["sales_equipment_id"]) if deal_data.get("sales_equipment_id") and int(deal_data.get("sales_equipment_id") or 0) > 0 else None
        else:
            new_s_eq_id = old_s_eq_id
        if "sales_equipment_name" in deal_data and deal_data.get("sales_equipment_name") is not None:
            new_s_eq_name = str(deal_data.get("sales_equipment_name") or "").strip()
        else:
            new_s_eq_name = old_s_eq_name
        if new_sales_items:
            if not new_s_eq_id and new_sales_items[0].get("sales_equipment_id"):
                new_s_eq_id = int(new_sales_items[0]["sales_equipment_id"])
            new_s_eq_name = format_sales_items_summary(new_sales_items, new_s_eq_name)
        elif new_s_eq_id and not new_s_eq_name:
            try:
                se_row = get_sales_equipment(new_s_eq_id)
                new_s_eq_name = se_row.get("name", "")
            except Exception:
                pass
        raw_desc = deal_data.get("description") if "description" in deal_data and deal_data["description"] is not None else old_desc
        serialized_desc = serialize_deal_description(
            raw_desc or "",
            deal_type=new_dtype,
            service_type=new_stype,
            closing_outcome=new_outcome,
            labor_cost=new_labor_cost,
            sales_equipment_id=new_s_eq_id,
            sales_equipment_name=new_s_eq_name,
            currency=new_currency,
            discount=new_discount,
            sales_items=new_sales_items,
            bank_name=new_bank_name,
        )

        if stage in ("ready", "completed", "cancelled", "paid", "issued"):
            completed_at = existing_completed_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        elif stage == "invoiced":
            completed_at = existing_completed_at
        else:
            completed_at = None

        custom_created_at = (deal_data.get("created_at") or "").strip()

        attached_parts = _get_deal_attached_parts(client, int(deal_id))
        parts_cost_sum = round(float(sum(item["quantity"] * item["purchase_price"] for item in attached_parts)), 2)
        parts_selling_sum = round(float(sum(item["quantity"] * item["selling_price"] for item in attached_parts)), 2)
        parts_qty_sum = _norm_qty(sum(item["quantity"] for item in attached_parts), 0.0)
        req_cost = float(deal_data.get("cost") or 0.0)
        final_cost = parts_cost_sum if attached_parts else req_cost

        payload = {
            "title": deal_data["title"].strip(),
            "client_id": client_id,
            "equipment_id": eq_id,
            "stage": stage,
            "amount": float(deal_data.get("amount") or 0.0),
            "cost": final_cost,
            "priority": deal_data.get("priority", "normal"),
            "responsible": (deal_data.get("responsible") or "Мастер-приемщик").strip(),
            "description": serialized_desc,
            "deadline": deal_data.get("deadline") or None,
            "completed_at": completed_at
        }
        if custom_created_at:
            payload["created_at"] = custom_created_at
        r = client.patch(f"/deals?id=eq.{deal_id}", json=payload)
        if r.status_code not in (200, 204):
            payload["id"] = deal_id
            payload["created_at"] = custom_created_at or str(existing_created_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            client.post("/deals", json=payload, headers={"Prefer": "resolution=merge-duplicates"})
        final_created_at = payload.get("created_at") or existing_created_at
        return {"id": deal_id, **payload, "created_at": final_created_at, "parts_count": parts_qty_sum, "parts_selling_total": parts_selling_sum, "labor_cost": new_labor_cost, "sales_equipment_id": new_s_eq_id, "sales_equipment_name": new_s_eq_name, "currency": new_currency, "discount": new_discount, "bank_name": new_bank_name, "sales_items": new_sales_items, "equipment_name": new_s_eq_name if (new_dtype == "sales" and new_s_eq_name) else "", "description": raw_desc, "deal_type": new_dtype, "service_type": new_stype, "closing_outcome": new_outcome, "message": "Сделка обновлена"}

def delete_deal(deal_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        client.delete(f"/deals?id=eq.{deal_id}")
        return {"id": deal_id, "message": "Сделка удалена"}

def _extract_warehouse_from_movement_comment(comment: str) -> str:
    if not comment:
        return "main"
    m = re.search(r'\[Склад:\s*(.*?)\]', comment)
    if m:
        return normalize_part_warehouse(m.group(1))
    return "main"

def _get_deal_attached_parts(client: LocalDatabaseClient, deal_id: int) -> List[Dict[str, Any]]:
    dpr = client.get("/deal_parts", params={"deal_id": f"eq.{deal_id}", "select": "*,parts(sku,name,category)"})
    sm_r = client.get("/stock_movements", params={"deal_id": f"eq.{deal_id}", "order": "id.desc"})
    movements = sm_r.json() if sm_r.status_code == 200 else []
    wh_by_dp: Dict[int, str] = {}
    wh_by_part: Dict[int, str] = {}
    for mv in movements:
        comm = str(mv.get("comment") or "")
        wh = _extract_warehouse_from_movement_comment(comm)
        m_dp = re.search(r'\[DP:(\d+)\]', comm)
        if m_dp:
            dp_key = int(m_dp.group(1))
            if dp_key not in wh_by_dp:
                wh_by_dp[dp_key] = wh
        pid = mv.get("part_id")
        if pid is not None and int(pid) not in wh_by_part:
            wh_by_part[int(pid)] = wh

    parts_list = []
    if dpr.status_code == 200:
        for dp in dpr.json() or []:
            p = dp.get("parts") or {}
            dp_id = int(dp.get("id")) if dp.get("id") is not None else 0
            p_id = int(dp.get("part_id")) if dp.get("part_id") is not None else 0
            wh_key = wh_by_dp.get(dp_id) or wh_by_part.get(p_id) or "main"
            parts_list.append({
                "deal_part_id": dp.get("id"),
                "part_id": dp.get("part_id"),
                "quantity": _norm_qty(dp.get("quantity"), 1.0),
                "purchase_price": round(_to_float(dp.get("purchase_price"), 0.0), 2),
                "selling_price": round(_to_float(dp.get("selling_price"), 0.0), 2),
                "sku": p.get("sku") or f"P-{dp.get('part_id')}",
                "part_name": p.get("name") or f"Запчасть #{dp.get('part_id')}",
                "part_category": p.get("category") or "Запчасти",
                "warehouse": wh_key,
                "warehouse_label": get_part_warehouse_label(wh_key),
            })
    return parts_list

def attach_part_to_deal(deal_id: int, part_id: int, quantity: float, warehouse: Optional[str] = "main") -> Dict[str, Any]:
    with get_database_client() as client:
        raw_qty = _to_float(quantity, 1.0)
        qty_to_deduct = _norm_qty(raw_qty if raw_qty > 0 else 1.0, 1.0)
        p = _get_part_with_client(client, part_id)
        unit_str = "л" if str(p.get("category") or "").strip() == "Масла и техжидкости" else "шт."
        wh = normalize_part_warehouse(warehouse)
        wh_label = get_part_warehouse_label(wh)
        stocks = dict(p.get("warehouse_stocks") or {"main": p.get("quantity", 0), "showcase": 0, "dealer1": 0})
        cur_wh_qty = _norm_qty(stocks.get(wh, 0), 0.0)
        if float(cur_wh_qty) < float(qty_to_deduct):
            raise ValueError(f"Недостаточно остатка на складе «{wh_label}»! В наличии на этом складе: {cur_wh_qty} {unit_str}")

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        dp_id = get_next_id(client, "deal_parts")
        p_price = round(_to_float(p.get("purchase_price"), 0.0), 2)
        s_price = round(_to_float(p.get("selling_price"), 0.0), 2)

        # Insert deal_parts
        post_res = client.post("/deal_parts", json={
            "id": dp_id,
            "deal_id": int(deal_id),
            "part_id": int(part_id),
            "quantity": qty_to_deduct,
            "purchase_price": p_price,
            "selling_price": s_price
        })
        if post_res.status_code not in (200, 201):
            raise RuntimeError(f"Не удалось списать запчасть в наряд: {post_res.text}")

        # Deduct part quantity from selected warehouse
        stocks[wh] = _norm_qty(max(0.0, float(cur_wh_qty) - float(qty_to_deduct)), 0.0)
        serialized_loc, stocks, new_qty = serialize_part_location(
            location=p.get("location") or "",
            warehouse_stocks=stocks,
        )
        client.patch(f"/parts?id=eq.{part_id}", json={"quantity": new_qty, "location": serialized_loc})

        # Record stock movement
        sm_id = get_next_id(client, "stock_movements")
        client.post("/stock_movements", json={
            "id": sm_id,
            "part_id": int(part_id),
            "type": "outgoing",
            "quantity": qty_to_deduct,
            "deal_id": int(deal_id),
            "comment": f"[Склад: {wh_label}] [DP:{dp_id}] Списание на сделку/наряд №{deal_id}",
            "created_at": now_str
        })

        # Recalculate cost & attached parts
        attached_parts = _get_deal_attached_parts(client, int(deal_id))
        total_cost = round(float(sum(item["quantity"] * item["purchase_price"] for item in attached_parts)), 2)
        total_selling = round(float(sum(item["quantity"] * item["selling_price"] for item in attached_parts)), 2)
        total_parts_qty = _norm_qty(sum(item["quantity"] for item in attached_parts), 0.0)
        client.patch(f"/deals?id=eq.{deal_id}", json={"cost": total_cost})

        return {
            "deal_part_id": dp_id,
            "part_id": int(part_id),
            "warehouse": wh,
            "warehouse_label": wh_label,
            "warehouse_stocks": stocks,
            "new_quantity": new_qty,
            "parts_cost": total_cost,
            "parts_selling_total": total_selling,
            "parts_count": total_parts_qty,
            "parts": attached_parts,
            "message": f"Запчасть «{p.get('name')}» ({qty_to_deduct} {unit_str}) списана со склада «{wh_label}»"
        }

def update_deal_part_quantity(deal_id: int, deal_part_id: int, new_quantity: float, warehouse: Optional[str] = None) -> Dict[str, Any]:
    target_qty = _norm_qty(new_quantity, 0.0)
    if float(target_qty) <= 0:
        return remove_part_from_deal(deal_id, deal_part_id)

    with get_database_client() as client:
        dp = client.get("/deal_parts", params={"id": f"eq.{deal_part_id}"}).json()
        if not dp:
            raise KeyError("Прикрепленная запчасть не найдена")
        row = dp[0]
        part_id = int(row.get("part_id"))
        old_qty = _norm_qty(row.get("quantity"), 1.0)
        delta = _norm_qty(float(target_qty) - float(old_qty), 0.0)

        existing_attached = _get_deal_attached_parts(client, int(deal_id))
        matched_dp = next((x for x in existing_attached if int(x.get("deal_part_id") or 0) == int(deal_part_id)), None)
        wh = normalize_part_warehouse(warehouse or (matched_dp.get("warehouse") if matched_dp else "main"))
        wh_label = get_part_warehouse_label(wh)

        p = _get_part_with_client(client, part_id)
        unit_str = "л" if str(p.get("category") or "").strip() == "Масла и техжидкости" else "шт."
        stocks = dict(p.get("warehouse_stocks") or {"main": p.get("quantity", 0), "showcase": 0, "dealer1": 0})
        cur_wh_stock = _norm_qty(stocks.get(wh, 0), 0.0)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if float(delta) > 0:
            if float(cur_wh_stock) < float(delta):
                raise ValueError(f"Недостаточно остатка на складе «{wh_label}»! Доступно для добавления: {cur_wh_stock} {unit_str}")
            stocks[wh] = _norm_qty(float(cur_wh_stock) - float(delta), 0.0)
            serialized_loc, stocks, new_stock = serialize_part_location(p.get("location") or "", warehouse_stocks=stocks)
            client.patch(f"/parts?id=eq.{part_id}", json={"quantity": new_stock, "location": serialized_loc})
            client.patch(f"/deal_parts?id=eq.{deal_part_id}", json={"quantity": target_qty})
            sm_id = get_next_id(client, "stock_movements")
            client.post("/stock_movements", json={
                "id": sm_id,
                "part_id": part_id,
                "type": "outgoing",
                "quantity": delta,
                "deal_id": int(deal_id),
                "comment": f"[Склад: {wh_label}] [DP:{deal_part_id}] Увеличение кол-ва запчасти (+{delta} {unit_str}) в наряде №{deal_id}",
                "created_at": now_str
            })
        elif float(delta) < 0:
            ret_qty = _norm_qty(abs(float(delta)), 0.0)
            stocks[wh] = _norm_qty(float(cur_wh_stock) + float(ret_qty), 0.0)
            serialized_loc, stocks, new_stock = serialize_part_location(p.get("location") or "", warehouse_stocks=stocks)
            client.patch(f"/parts?id=eq.{part_id}", json={"quantity": new_stock, "location": serialized_loc})
            client.patch(f"/deal_parts?id=eq.{deal_part_id}", json={"quantity": target_qty})
            sm_id = get_next_id(client, "stock_movements")
            client.post("/stock_movements", json={
                "id": sm_id,
                "part_id": part_id,
                "type": "incoming",
                "quantity": ret_qty,
                "deal_id": int(deal_id),
                "comment": f"[Склад: {wh_label}] [DP:{deal_part_id}] Частичный возврат запчасти (-{ret_qty} {unit_str}) из наряда №{deal_id}",
                "created_at": now_str
            })
        else:
            new_stock = _norm_qty(p.get("quantity"), 0.0)

        attached_parts = _get_deal_attached_parts(client, int(deal_id))
        total_cost = round(float(sum(item["quantity"] * item["purchase_price"] for item in attached_parts)), 2)
        total_selling = round(float(sum(item["quantity"] * item["selling_price"] for item in attached_parts)), 2)
        total_parts_qty = _norm_qty(sum(item["quantity"] for item in attached_parts), 0.0)
        client.patch(f"/deals?id=eq.{deal_id}", json={"cost": total_cost})

        return {
            "deal_part_id": int(deal_part_id),
            "part_id": part_id,
            "warehouse": wh,
            "warehouse_label": wh_label,
            "warehouse_stocks": stocks,
            "quantity": target_qty,
            "new_quantity": new_stock,
            "parts_cost": total_cost,
            "parts_selling_total": total_selling,
            "parts_count": total_parts_qty,
            "parts": attached_parts,
            "message": f"Количество запчасти «{p.get('name')}» (склад «{wh_label}») изменено на {target_qty} {unit_str}"
        }

def remove_part_from_deal(deal_id: int, deal_part_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        dp = client.get("/deal_parts", params={"id": f"eq.{deal_part_id}"}).json()
        if not dp:
            raise KeyError("Прикрепленная запчасть не найдена")
        row = dp[0]
        part_id = int(row.get("part_id"))
        qty = _norm_qty(row.get("quantity"), 1.0)

        existing_attached = _get_deal_attached_parts(client, int(deal_id))
        matched_dp = next((x for x in existing_attached if int(x.get("deal_part_id") or 0) == int(deal_part_id)), None)
        wh = normalize_part_warehouse(matched_dp.get("warehouse") if matched_dp else "main")
        wh_label = get_part_warehouse_label(wh)

        # Delete deal_part
        client.delete(f"/deal_parts?id=eq.{deal_part_id}")

        # Return stock to the warehouse it was taken from
        p = _get_part_with_client(client, part_id)
        stocks = dict(p.get("warehouse_stocks") or {"main": p.get("quantity", 0), "showcase": 0, "dealer1": 0})
        stocks[wh] = _norm_qty(_to_float(stocks.get(wh), 0.0) + float(qty), 0.0)
        serialized_loc, stocks, new_qty = serialize_part_location(p.get("location") or "", warehouse_stocks=stocks)
        client.patch(f"/parts?id=eq.{part_id}", json={"quantity": new_qty, "location": serialized_loc})

        # Record stock movement return
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sm_id = get_next_id(client, "stock_movements")
        client.post("/stock_movements", json={
            "id": sm_id,
            "part_id": part_id,
            "type": "incoming",
            "quantity": qty,
            "deal_id": int(deal_id),
            "comment": f"[Склад: {wh_label}] [DP:{deal_part_id}] Возврат запчасти со сделки/наряда №{deal_id}",
            "created_at": now_str
        })

        # Recalculate cost & attached parts
        attached_parts = _get_deal_attached_parts(client, int(deal_id))
        total_cost = round(float(sum(item["quantity"] * item["purchase_price"] for item in attached_parts)), 2)
        total_selling = round(float(sum(item["quantity"] * item["selling_price"] for item in attached_parts)), 2)
        total_parts_qty = _norm_qty(sum(item["quantity"] for item in attached_parts), 0.0)
        client.patch(f"/deals?id=eq.{deal_id}", json={"cost": total_cost})

        return {
            "part_id": part_id,
            "warehouse": wh,
            "warehouse_label": wh_label,
            "warehouse_stocks": stocks,
            "new_quantity": new_qty,
            "parts_cost": total_cost,
            "parts_selling_total": total_selling,
            "parts_count": total_parts_qty,
            "parts": attached_parts,
            "message": f"Запчасть возвращена на склад «{wh_label}»"
        }

# ==================== TASKS ====================

def serialize_task_notes(notes: str, responsible: Optional[str] = None) -> str:
    base = notes or ""
    base = re.sub(r'\[RESPONSIBLE:[^\]]*\]', '', base).strip()
    if responsible and responsible.strip():
        tag = f"[RESPONSIBLE:{responsible.strip()}]"
        return f"{base}\n{tag}".strip() if base else tag
    return base

def parse_task_notes(raw_notes: str) -> tuple[str, str]:
    if not raw_notes:
        return "", ""
    m = re.search(r'\[RESPONSIBLE:([^\]]+)\]', raw_notes)
    responsible = m.group(1).strip() if m else ""
    clean_notes = re.sub(r'\[RESPONSIBLE:[^\]]*\]', '', raw_notes).strip()
    return clean_notes, responsible

def list_tasks(status: Optional[str] = None) -> List[Dict[str, Any]]:
    if not DATABASE_READY:
        return []
    with get_database_client() as client:
        params = {"select": "*,clients(name,company),deals(title)", "order": "due_date.asc"}
        if status and status != "all":
            params["status"] = f"eq.{status}"
        r = client.get("/tasks", params=params)
        if r.status_code != 200:
            return []
        items = []
        for t in r.json():
            cl = t.get("clients") or {}
            dl = t.get("deals") or {}
            item = dict(t)
            item.pop("clients", None)
            item.pop("deals", None)
            clean_notes, resp = parse_task_notes(item.get("notes") or "")
            item["notes"] = clean_notes
            item["responsible"] = resp
            item["client_name"] = cl.get("name", "")
            item["client_company"] = cl.get("company", "")
            item["deal_title"] = dl.get("title", "")
            items.append(item)
        return items

def create_task(task_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        next_id = get_next_id(client, "tasks")
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        raw_notes = (task_data.get("notes") or "").strip()
        responsible = (task_data.get("responsible") or "").strip()
        serialized_notes = serialize_task_notes(raw_notes, responsible)
        payload = {
            "id": next_id,
            "title": task_data["title"].strip(),
            "deal_id": task_data.get("deal_id") if task_data.get("deal_id") and task_data.get("deal_id") > 0 else None,
            "client_id": task_data.get("client_id") if task_data.get("client_id") and task_data.get("client_id") > 0 else None,
            "due_date": task_data["due_date"].strip(),
            "priority": task_data.get("priority", "normal"),
            "status": task_data.get("status", "pending"),
            "remind": int(task_data.get("remind", 1)),
            "notes": serialized_notes,
            "created_at": now_str
        }
        r = client.post("/tasks", json=payload)
        if r.status_code not in (200, 201):
            raise Exception(r.text)
        res = r.json()
        item = res[0] if isinstance(res, list) else res
        item["responsible"] = responsible
        item["notes"] = raw_notes
        item["message"] = "Задача добавлена в планировщик"
        return item

def toggle_task(task_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        r = client.get("/tasks", params={"id": f"eq.{task_id}"})
        rows = r.json()
        if not rows:
            raise KeyError("Задача не найдена")
        curr = rows[0].get("status", "pending")
        new_status = "completed" if curr != "completed" else "pending"
        client.patch(f"/tasks?id=eq.{task_id}", json={"status": new_status})
        return {"id": task_id, "status": new_status, "message": "Статус задачи изменен"}

def update_task(task_id: int, task_data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        r = client.get("/tasks", params={"id": f"eq.{task_id}"})
        rows = r.json()
        if not rows:
            raise KeyError("Задача не найдена")

        existing = rows[0]
        old_notes, old_resp = parse_task_notes(existing.get("notes") or "")
        raw_notes = task_data.get("notes") if "notes" in task_data and task_data["notes"] is not None else old_notes
        responsible = task_data.get("responsible") if "responsible" in task_data and task_data["responsible"] is not None else old_resp
        serialized_notes = serialize_task_notes((raw_notes or "").strip(), (responsible or "").strip())

        payload: Dict[str, Any] = {"notes": serialized_notes}
        if "title" in task_data and task_data["title"]:
            payload["title"] = task_data["title"].strip()
        if "due_date" in task_data and task_data["due_date"]:
            payload["due_date"] = task_data["due_date"].strip()
        if "priority" in task_data and task_data["priority"]:
            payload["priority"] = task_data["priority"]
        if "status" in task_data and task_data["status"]:
            payload["status"] = task_data["status"]
        if "deal_id" in task_data:
            payload["deal_id"] = task_data["deal_id"] if task_data["deal_id"] and task_data["deal_id"] > 0 else None
        if "client_id" in task_data:
            payload["client_id"] = task_data["client_id"] if task_data["client_id"] and task_data["client_id"] > 0 else None
        if "remind" in task_data and task_data["remind"] is not None:
            payload["remind"] = int(task_data["remind"])

        client.patch(f"/tasks?id=eq.{task_id}", json=payload)
        return {
            "id": task_id,
            "message": "Задача успешно обновлена",
            "responsible": responsible,
            "notes": raw_notes
        }

def delete_task(task_id: int) -> Dict[str, Any]:
    with get_database_client() as client:
        client.delete(f"/tasks?id=eq.{task_id}")
        return {"id": task_id, "message": "Задача удалена"}

# ==================== DASHBOARD METRICS ====================

def _extract_deal_year_month(d: Dict[str, Any], closed_stages: tuple) -> tuple[Optional[int], Optional[int]]:
    dt_value = (d.get("completed_at") or d.get("created_at")) if d.get("stage") in closed_stages else (d.get("created_at") or d.get("completed_at"))
    if not dt_value:
        return None, None
    dt_str = dt_value.isoformat() if hasattr(dt_value, "isoformat") else str(dt_value).strip()
    if len(dt_str) >= 7 and dt_str[:4].isdigit() and dt_str[5:7].isdigit():
        return int(dt_str[:4]), int(dt_str[5:7])
    return None, None

def get_dashboard_metrics(year: Optional[str] = None, month: Optional[str] = None) -> Dict[str, Any]:
    if not DATABASE_READY:
        return {
            "total_revenue": 0,
            "total_revenue_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
            "total_cost_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
            "net_profit": 0,
            "net_profit_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
            "active_volume_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
            "margin_percent": 0,
            "active_deals_count": 0,
            "total_clients": 0,
            "total_equipment": 0,
            "total_parts": 0,
            "total_tasks": 0,
            "total_users": 0,
            "warehouse_value": 0,
            "critical_parts_count": 0,
            "low_stock_parts": 0,
            "monthly_data": [],
            "top_clients": [],
            "critical_parts": [],
            "mechanics_revenue": [],
            "available_years": [datetime.now().year],
            "selected_year": "all",
            "selected_month": "all"
        }
    with get_database_client() as client:
        all_deals = client.get("/deals", params={"select": "*,clients(name,company,notes),equipment(name)", "order": "id.desc"}).json() or []
        closed_stages = ("completed", "ready", "invoiced", "paid", "issued", "closed", "parts_paid", "parts_shipped", "sales_delivered")

        years_set = {datetime.now().year, datetime.now().year - 1, datetime.now().year - 2}
        for d in all_deals:
            raw_d_desc = d.get("description") or ""
            clean_desc, dtype, stype, outcome = parse_deal_description(raw_d_desc, d.get("title") or "")
            s_extra = extract_deal_sales_extra(raw_d_desc)
            d["deal_type"] = dtype
            d["service_type"] = stype
            d["closing_outcome"] = outcome
            d["currency"] = s_extra["currency"]
            d["discount"] = s_extra["discount"]
            d["sales_items"] = s_extra["sales_items"]
            yr, _ = _extract_deal_year_month(d, closed_stages)
            if yr:
                years_set.add(yr)

        available_years = sorted(years_set, reverse=True)
        filter_year: Optional[int] = int(year) if (year and str(year).strip().isdigit()) else None
        filter_month: Optional[int] = int(month) if (month and str(month).strip().isdigit() and 1 <= int(month) <= 12) else None

        if filter_year is not None or filter_month is not None:
            deals = []
            for d in all_deals:
                yr, mo = _extract_deal_year_month(d, closed_stages)
                if filter_year is not None and yr != filter_year:
                    continue
                if filter_month is not None and mo != filter_month:
                    continue
                deals.append(d)
        else:
            deals = all_deals

        completed = [d for d in deals if d.get("stage") in closed_stages and d.get("closing_outcome") != "failed"]
        active = [d for d in deals if d.get("stage") not in closed_stages and d.get("stage") != "cancelled" and d.get("closing_outcome") != "failed"]

        # 1. Service metrics (overall & by closing stage: ready, invoiced, completed/paid)
        service_deals = [d for d in deals if d.get("deal_type") not in ("parts_sale", "sales")]
        service_completed = [d for d in completed if d.get("deal_type") not in ("parts_sale", "sales")]
        service_active = [d for d in active if d.get("deal_type") not in ("parts_sale", "sales")]
        service_rev = sum(_to_float(d.get("amount")) for d in service_completed)
        service_cost = sum(_to_float(d.get("cost")) for d in service_completed)
        service_profit = service_rev - service_cost

        def _calc_service_subset(sub_deals: List[Dict[str, Any]]) -> Dict[str, Any]:
            s_rev = round(sum(_to_float(x.get("amount")) for x in sub_deals), 2)
            s_cost = round(sum(_to_float(x.get("cost")) for x in sub_deals), 2)
            s_prof = round(s_rev - s_cost, 2)
            s_marg = round((s_prof / s_rev * 100), 1) if s_rev > 0 else 0
            return {
                "revenue": s_rev,
                "cost": s_cost,
                "profit": s_prof,
                "margin": s_marg,
                "count": len(sub_deals),
            }

        service_by_stage = {
            "all": _calc_service_subset(service_completed),
            "ready": _calc_service_subset([d for d in service_completed if d.get("stage") == "ready"]),
            "invoiced": _calc_service_subset([d for d in service_completed if d.get("stage") == "invoiced"]),
            "paid": _calc_service_subset([d for d in service_completed if d.get("stage") in ("completed", "paid", "issued")]),
        }

        # 2. Parts sale metrics
        parts_deals = [d for d in deals if d.get("deal_type") == "parts_sale"]
        parts_completed = [d for d in completed if d.get("deal_type") == "parts_sale"]
        parts_active = [d for d in active if d.get("deal_type") == "parts_sale"]
        parts_rev = sum(_to_float(d.get("amount")) for d in parts_completed)
        parts_cost = sum(_to_float(d.get("cost")) for d in parts_completed)
        parts_profit = parts_rev - parts_cost

        # 3. Sales department metrics (overall & by category: Строительная и коммунальная техника / Сельскохозяйственная техника)
        _ensure_sales_equipment_table(client)
        sales_eq_rows = client.get("/sales_equipment", params={"select": "*"}).json() or []
        sales_eq_by_id = {int(r["id"]): normalize_sales_equipment_category(r.get("category")) for r in sales_eq_rows if r.get("id") is not None}
        sales_eq_by_name = {(r.get("name") or "").strip().lower(): normalize_sales_equipment_category(r.get("category")) for r in sales_eq_rows if r.get("name")}

        def _resolve_item_category(it_obj: Dict[str, Any]) -> str:
            se_id = it_obj.get("sales_equipment_id")
            if se_id and int(se_id) in sales_eq_by_id:
                return sales_eq_by_id[int(se_id)]
            nm = (it_obj.get("name") or "").strip().lower()
            if nm and nm in sales_eq_by_name:
                return sales_eq_by_name[nm]
            return normalize_sales_equipment_category(it_obj.get("category"))

        sales_deals = [d for d in deals if d.get("deal_type") == "sales"]
        sales_completed = [d for d in completed if d.get("deal_type") == "sales"]
        sales_active = [d for d in active if d.get("deal_type") == "sales"]
        sales_rev = sum(_to_float(d.get("amount")) for d in sales_completed)
        sales_cost = sum(_to_float(d.get("cost")) for d in sales_completed)
        sales_profit = sales_rev - sales_cost

        sales_analytics: Dict[str, Dict[str, Any]] = {
            "all": {
                "label": "Вся спецтехника",
                "revenue": 0.0,
                "by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "completed_count": len(sales_completed),
                "active_count": len(sales_active),
                "active_volume": 0.0,
                "active_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "units_sold": 0,
            },
            "construction": {
                "label": "Строительная и коммунальная техника",
                "revenue": 0.0,
                "by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "completed_count": 0,
                "active_count": 0,
                "active_volume": 0.0,
                "active_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "units_sold": 0,
            },
            "agriculture": {
                "label": "Сельскохозяйственная техника",
                "revenue": 0.0,
                "by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "completed_count": 0,
                "active_count": 0,
                "active_volume": 0.0,
                "active_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "units_sold": 0,
            },
        }

        def _cat_key(cat_name: str) -> str:
            return "agriculture" if cat_name == "Сельскохозяйственная техника" else "construction"

        for sd in sales_completed:
            amt = _to_float(sd.get("amount"), 0.0)
            curr = (sd.get("currency") or "AMD").upper()
            if curr not in ("AMD", "USD", "EUR"):
                curr = "AMD"
            sales_analytics["all"]["revenue"] += amt
            sales_analytics["all"]["by_currency"][curr] += amt

            s_items = sd.get("sales_items") or []
            if s_items:
                raw_sub = sum(_to_float(it.get("price"), 0.0) * _to_float(it.get("quantity"), 1.0) for it in s_items)
                seen_cats = set()
                for idx_it, it in enumerate(s_items):
                    ck = _cat_key(_resolve_item_category(it))
                    seen_cats.add(ck)
                    qty_val = _norm_qty(it.get("quantity"), 1)
                    sales_analytics["all"]["units_sold"] += qty_val
                    sales_analytics[ck]["units_sold"] += qty_val
                    if raw_sub > 0:
                        item_share = amt * ((_to_float(it.get("price"), 0.0) * _to_float(it.get("quantity"), 1.0)) / raw_sub)
                    else:
                        item_share = amt / len(s_items)
                    sales_analytics[ck]["revenue"] += item_share
                    sales_analytics[ck]["by_currency"][curr] += item_share
                for ck in seen_cats:
                    sales_analytics[ck]["completed_count"] += 1
            else:
                ck = _cat_key(normalize_sales_equipment_category(sd.get("title") or ""))
                sales_analytics["all"]["units_sold"] += 1
                sales_analytics[ck]["units_sold"] += 1
                sales_analytics[ck]["completed_count"] += 1
                sales_analytics[ck]["revenue"] += amt
                sales_analytics[ck]["by_currency"][curr] += amt

        for sd in sales_active:
            amt = _to_float(sd.get("amount"), 0.0)
            curr = (sd.get("currency") or "AMD").upper()
            if curr not in ("AMD", "USD", "EUR"):
                curr = "AMD"
            sales_analytics["all"]["active_volume"] += amt
            sales_analytics["all"]["active_by_currency"][curr] += amt
            s_items = sd.get("sales_items") or []
            if s_items:
                raw_sub = sum(_to_float(it.get("price"), 0.0) * _to_float(it.get("quantity"), 1.0) for it in s_items)
                seen_cats = set()
                for it in s_items:
                    ck = _cat_key(_resolve_item_category(it))
                    seen_cats.add(ck)
                    if raw_sub > 0:
                        item_share = amt * ((_to_float(it.get("price"), 0.0) * _to_float(it.get("quantity"), 1.0)) / raw_sub)
                    else:
                        item_share = amt / len(s_items)
                    sales_analytics[ck]["active_volume"] += item_share
                    sales_analytics[ck]["active_by_currency"][curr] += item_share
                for ck in seen_cats:
                    sales_analytics[ck]["active_count"] += 1
            else:
                ck = _cat_key(normalize_sales_equipment_category(sd.get("title") or ""))
                sales_analytics[ck]["active_count"] += 1
                sales_analytics[ck]["active_volume"] += amt
                sales_analytics[ck]["active_by_currency"][curr] += amt

        for k_an, v_an in sales_analytics.items():
            v_an["revenue"] = round(v_an["revenue"], 2)
            v_an["active_volume"] = round(v_an["active_volume"], 2)
            v_an["by_currency"] = {ck: round(cv, 2) for ck, cv in v_an["by_currency"].items()}
            v_an["active_by_currency"] = {ck: round(cv, 2) for ck, cv in v_an["active_by_currency"].items()}

        total_rev = service_rev + parts_rev + sales_rev
        total_cost = service_cost + parts_cost + sales_cost
        net_profit = total_rev - total_cost

        # Aggregate total revenue, cost, profit, and active pipeline strictly by matching currency (AMD / USD / EUR)
        total_revenue_by_currency: Dict[str, float] = {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}
        total_cost_by_currency: Dict[str, float] = {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}
        net_profit_by_currency: Dict[str, float] = {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}
        for d in completed:
            curr = (d.get("currency") or "AMD").upper()
            if curr not in total_revenue_by_currency:
                curr = "AMD"
            amt = _to_float(d.get("amount"), 0.0)
            cst = _to_float(d.get("cost"), 0.0)
            total_revenue_by_currency[curr] += amt
            total_cost_by_currency[curr] += cst
            net_profit_by_currency[curr] += (amt - cst)

        active_volume_by_currency: Dict[str, float] = {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}
        for d in active:
            curr = (d.get("currency") or "AMD").upper()
            if curr not in active_volume_by_currency:
                curr = "AMD"
            active_volume_by_currency[curr] += _to_float(d.get("amount"), 0.0)

        total_revenue_by_currency = {k: round(v, 2) for k, v in total_revenue_by_currency.items()}
        total_cost_by_currency = {k: round(v, 2) for k, v in total_cost_by_currency.items()}
        net_profit_by_currency = {k: round(v, 2) for k, v in net_profit_by_currency.items()}
        active_volume_by_currency = {k: round(v, 2) for k, v in active_volume_by_currency.items()}

        # Warehouse parts
        parts = client.get("/parts", params={"select": "*"}).json() or []
        inv_cost = 0.0
        inv_retail = 0.0
        critical_list = []
        for p in parts:
            qty = _to_float(p.get("quantity"), 0.0)
            p_price = _to_float(p.get("purchase_price"), 0.0)
            s_price = _to_float(p.get("selling_price"), 0.0)
            min_th = _to_float(p.get("min_threshold"), 2.0)
            inv_cost += qty * p_price
            inv_retail += qty * s_price
            if qty <= min_th:
                clean_loc, _ = parse_part_location(p.get("location") or "", qty)
                critical_list.append({
                    "id": p.get("id"),
                    "name": p.get("name") or "Без названия",
                    "sku": p.get("sku") or "—",
                    "category": p.get("category") or "",
                    "quantity": int(qty) if qty.is_integer() else round(qty, 2),
                    "min_threshold": int(min_th) if min_th.is_integer() else round(min_th, 2),
                    "location": clean_loc or "Оснавной",
                    "purchase_price": round(p_price, 2),
                    "selling_price": round(s_price, 2)
                })

        critical_list.sort(key=lambda x: x["quantity"])
        low_stock = len(critical_list)

        clients = client.get("/clients", params={"select": "id,name,company"}).json() or []
        equipment = client.get("/equipment", params={"select": "id"}).json() or []
        users = client.get("/users", params={"select": "id,username,full_name,role,phone"}).json() or []

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        tasks = client.get("/tasks", params={"select": "id,due_date,status"}).json() or []
        overdue = sum(1 for t in tasks if t.get("status") != "completed" and (t.get("due_date") or "") < now_str)

        stages = {}
        for d in deals:
            st = d.get("stage", "new")
            if st not in stages:
                stages[st] = {"count": 0, "amount": 0.0}
            stages[st]["count"] += 1
            stages[st]["amount"] += _to_float(d.get("amount"))

        # Recent deals format
        recent = []
        for d in deals[:8]:
            cl = d.get("clients") or {}
            eq = d.get("equipment") or {}
            clean_desc, dtype, stype, outcome = parse_deal_description(d.get("description") or "", d.get("title") or "")
            recent.append({
                "id": d.get("id"),
                "title": d.get("title"),
                "deal_type": dtype,
                "service_type": stype,
                "closing_outcome": outcome,
                "amount": d.get("amount"),
                "stage": d.get("stage"),
                "created_at": d.get("created_at"),
                "completed_at": d.get("completed_at"),
                "client_id": d.get("client_id"),
                "client_name": cl.get("name") or "—",
                "client_company": cl.get("company") or "",
                "client_priority_category": extract_client_contacts_data(cl.get("notes") or "")["priority_category"],
                "equipment_name": eq.get("name") or "—"
            })

        # Top clients by revenue (STO vs Sales Department)
        sto_client_spent: Dict[int, Dict[str, Any]] = {}
        sales_client_spent: Dict[int, Dict[str, Any]] = {}
        for d in deals:
            cid = d.get("client_id")
            if not cid:
                continue
            if d.get("closing_outcome") == "failed" or d.get("stage") == "cancelled":
                continue
            amt = _to_float(d.get("amount"), 0.0)
            cl = d.get("clients") or {}
            c_name = cl.get("name") or f"Клиент #{cid}"
            c_comp = cl.get("company") or ""
            is_sales_deal = d.get("deal_type") == "sales"
            target_map = sales_client_spent if is_sales_deal else sto_client_spent
            curr = (d.get("currency") or "AMD").upper()
            if curr not in ("AMD", "USD", "EUR"):
                curr = "AMD"
            if cid not in target_map:
                target_map[cid] = {
                    "id": cid,
                    "name": c_name,
                    "company": c_comp,
                    "priority_category": extract_client_contacts_data(cl.get("notes") or "")["priority_category"],
                    "total_spent": 0.0,
                    "by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                    "completed_deals": 0,
                    "deals_count": 0
                }
            target_map[cid]["deals_count"] += 1
            if d.get("stage") in closed_stages or amt > 0:
                target_map[cid]["completed_deals"] += 1
                target_map[cid]["total_spent"] += amt
                target_map[cid]["by_currency"][curr] += amt

        top_clients = list(sto_client_spent.values())
        top_clients.sort(key=lambda x: (x["total_spent"], x["completed_deals"], x["deals_count"]), reverse=True)
        top_clients = top_clients[:5]

        sales_top_clients = list(sales_client_spent.values())
        sales_top_clients.sort(key=lambda x: (x["completed_deals"], x["total_spent"], x["deals_count"]), reverse=True)
        sales_top_clients = sales_top_clients[:5]

        # Monthly chart data (STO and Sales Department)
        month_names = {
            1: "Янв", 2: "Фев", 3: "Мар", 4: "Апр", 5: "Май", 6: "Июн",
            7: "Июл", 8: "Авг", 9: "Сен", 10: "Окт", 11: "Ноя", 12: "Дек"
        }
        monthly_map: Dict[str, Dict[str, Any]] = {}
        sales_monthly_map: Dict[str, Dict[str, Any]] = {}
        now = datetime.now()
        if filter_year is not None and filter_month is None:
            for m_idx in range(1, 13):
                k = f"{filter_year}-{m_idx:02d}"
                m_label = f"{month_names.get(m_idx, str(m_idx))} {str(filter_year)[2:]}"
                monthly_map[k] = {"month": m_label, "revenue": 0.0, "cost": 0.0, "deals_count": 0}
                sales_monthly_map[k] = {"month": m_label, "revenue": 0.0, "by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}, "deals_count": 0, "units_sold": 0}
        elif filter_month is not None:
            ref_year = filter_year or now.year
            for i in range(5, -1, -1):
                m_idx = (filter_month - i - 1) % 12 + 1
                y_offset = (filter_month - i - 1) // 12
                yr = ref_year + y_offset
                k = f"{yr}-{m_idx:02d}"
                m_label = f"{month_names.get(m_idx, str(m_idx))} {str(yr)[2:]}"
                monthly_map[k] = {"month": m_label, "revenue": 0.0, "cost": 0.0, "deals_count": 0}
                sales_monthly_map[k] = {"month": m_label, "revenue": 0.0, "by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}, "deals_count": 0, "units_sold": 0}
        else:
            for i in range(5, -1, -1):
                m_idx = (now.month - i - 1) % 12 + 1
                y_offset = (now.month - i - 1) // 12
                yr = now.year + y_offset
                k = f"{yr}-{m_idx:02d}"
                m_label = f"{month_names.get(m_idx, str(m_idx))} {str(yr)[2:]}"
                monthly_map[k] = {"month": m_label, "revenue": 0.0, "cost": 0.0, "deals_count": 0}
                sales_monthly_map[k] = {"month": m_label, "revenue": 0.0, "by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0}, "deals_count": 0, "units_sold": 0}

        chart_source_deals = deals if (filter_year is not None or filter_month is not None) else all_deals
        for d in chart_source_deals:
            if d.get("stage") in closed_stages and d.get("closing_outcome") != "failed":
                yr, mo = _extract_deal_year_month(d, closed_stages)
                amt = _to_float(d.get("amount"), 0.0)
                c_cost = _to_float(d.get("cost"), 0.0)
                is_sales_deal = d.get("deal_type") == "sales"
                curr = (d.get("currency") or "AMD").upper()
                if curr not in ("AMD", "USD", "EUR"):
                    curr = "AMD"
                target_k = f"{yr}-{mo:02d}" if (yr and mo) else None
                if target_k not in monthly_map and filter_year is None and filter_month is None:
                    cur_fallback = f"{now.year}-{now.month:02d}"
                    if cur_fallback in monthly_map:
                        target_k = cur_fallback
                if target_k and target_k in monthly_map:
                    if is_sales_deal:
                        sales_monthly_map[target_k]["revenue"] += amt
                        sales_monthly_map[target_k]["by_currency"][curr] += amt
                        sales_monthly_map[target_k]["deals_count"] += 1
                        s_items = d.get("sales_items") or []
                        units_cnt = sum(_norm_qty(it.get("quantity"), 1) for it in s_items) if s_items else 1
                        sales_monthly_map[target_k]["units_sold"] += units_cnt
                    else:
                        monthly_map[target_k]["revenue"] += amt
                        monthly_map[target_k]["cost"] += c_cost
                        monthly_map[target_k]["deals_count"] += 1

        cur_k = f"{filter_year or now.year}-{(filter_month or now.month):02d}"
        sto_total_rev = service_rev + parts_rev
        sto_total_cost = service_cost + parts_cost
        if sum(m["revenue"] for m in monthly_map.values()) == 0 and sto_total_rev > 0 and cur_k in monthly_map:
            monthly_map[cur_k]["revenue"] = sto_total_rev
            monthly_map[cur_k]["cost"] = sto_total_cost
        if sum(m["revenue"] for m in sales_monthly_map.values()) == 0 and sales_rev > 0 and cur_k in sales_monthly_map:
            sales_monthly_map[cur_k]["revenue"] = sales_rev
            sales_monthly_map[cur_k]["deals_count"] = len(sales_completed)

        monthly_data = list(monthly_map.values())
        sales_monthly_data = list(sales_monthly_map.values())

        # Employees Revenue & Efficiency Breakdown
        # Splits revenue and cost equally among all responsible employees when multiple are assigned to a deal,
        # and keeps AMD / USD / EUR strictly separated without mixing currencies.
        def _new_emp_entry(user_id_val: Any, name_val: str, username_val: str) -> Dict[str, Any]:
            return {
                "user_id": user_id_val,
                "name": name_val,
                "username": username_val,
                "completed_deals_count": 0,
                "completed_deals_share": 0.0,
                "active_deals_count": 0,
                "total_revenue": 0.0,
                "total_cost": 0.0,
                "net_profit": 0.0,
                "avg_deal": 0.0,
                "revenue_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "cost_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "profit_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "deals_count_by_currency": {"AMD": 0, "USD": 0, "EUR": 0},
                "avg_deal_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
            }

        mechanics_map: Dict[str, Dict[str, Any]] = {}
        all_users_lookup: Dict[str, Dict[str, Any]] = {}
        for u in users:
            uid = str(u.get("id"))
            u_name = u.get("full_name") or u.get("username") or ""
            u_uname = u.get("username") or ""
            all_users_lookup[uid] = {"user_id": u.get("id"), "name": u_name, "username": u_uname}
            if u.get("role") in ("mechanic", "sales_manager", "manager", "moderator"):
                mechanics_map[uid] = _new_emp_entry(u.get("id"), u_name, u_uname)

        for d in deals:
            resp_raw = (d.get("responsible") or "").strip()
            if not resp_raw:
                continue

            resp_list = [r.strip() for r in resp_raw.split(",") if r.strip()]
            if not resp_list:
                continue

            d_amt = _to_float(d.get("amount"), 0.0)
            d_cost = _to_float(d.get("cost"), 0.0)
            d_curr = str(d.get("currency") or "AMD").strip().upper()
            if d_curr not in ("AMD", "USD", "EUR"):
                d_curr = "AMD"
            matched_keys: List[str] = []
            seen_keys = set()

            for resp in resp_list:
                matched_key = None
                resp_lower = resp.lower()
                # 1. Exact match against registered users / mechanics_map first
                for mid, mdata in mechanics_map.items():
                    if resp_lower == mdata["name"].lower() or (mdata["username"] and resp_lower == mdata["username"].lower()):
                        matched_key = mid
                        break
                if not matched_key:
                    for uid, udata in all_users_lookup.items():
                        if resp_lower == udata["name"].lower() or (udata["username"] and resp_lower == udata["username"].lower()):
                            if uid not in mechanics_map:
                                mechanics_map[uid] = _new_emp_entry(udata["user_id"], udata["name"], udata["username"])
                            matched_key = uid
                            break
                # 2. Substring fallback match
                if not matched_key:
                    for mid, mdata in mechanics_map.items():
                        m_name = mdata["name"].lower()
                        if resp_lower in m_name or m_name in resp_lower:
                            matched_key = mid
                            break
                if not matched_key:
                    for uid, udata in all_users_lookup.items():
                        u_name = udata["name"].lower()
                        if resp_lower in u_name or u_name in resp_lower:
                            if uid not in mechanics_map:
                                mechanics_map[uid] = _new_emp_entry(udata["user_id"], udata["name"], udata["username"])
                            matched_key = uid
                            break

                if not matched_key:
                    matched_key = f"resp_{resp_lower}"
                    if matched_key not in mechanics_map:
                        mechanics_map[matched_key] = _new_emp_entry(None, resp, resp)

                if matched_key not in seen_keys:
                    seen_keys.add(matched_key)
                    matched_keys.append(matched_key)

            share_count = len(matched_keys)
            if share_count == 0:
                continue

            share_amt = d_amt / share_count
            share_cost = d_cost / share_count
            stage_norm = str(d.get("stage") or "").strip().lower()
            is_failed = (d.get("closing_outcome") == "failed" or stage_norm == "cancelled")

            for mkey in matched_keys:
                entry = mechanics_map[mkey]
                if stage_norm in closed_stages and not is_failed:
                    entry["completed_deals_count"] += 1
                    entry["completed_deals_share"] += (1.0 / share_count)
                    entry["total_revenue"] += share_amt
                    entry["total_cost"] += share_cost
                    entry["revenue_by_currency"][d_curr] += share_amt
                    entry["cost_by_currency"][d_curr] += share_cost
                    entry["deals_count_by_currency"][d_curr] += 1
                elif stage_norm not in closed_stages and not is_failed:
                    entry["active_deals_count"] += 1

        mechanics_revenue = list(mechanics_map.values())
        for m in mechanics_revenue:
            m["revenue_by_currency"] = {ck: round(cv, 2) for ck, cv in m["revenue_by_currency"].items()}
            m["cost_by_currency"] = {ck: round(cv, 2) for ck, cv in m["cost_by_currency"].items()}
            m["profit_by_currency"] = {
                ck: round(m["revenue_by_currency"][ck] - m["cost_by_currency"][ck], 2)
                for ck in ("AMD", "USD", "EUR")
            }
            m["avg_deal_by_currency"] = {
                ck: (round(m["revenue_by_currency"][ck] / m["deals_count_by_currency"][ck], 2) if m["deals_count_by_currency"][ck] > 0 else 0.0)
                for ck in ("AMD", "USD", "EUR")
            }
            m["net_profit"] = round(m["total_revenue"] - m["total_cost"], 2)
            m["total_revenue"] = round(m["total_revenue"], 2)
            m["total_cost"] = round(m["total_cost"], 2)
            m["completed_deals_share"] = round(m.get("completed_deals_share", 0.0), 2)
            m["avg_deal"] = round(m["total_revenue"] / m["completed_deals_count"], 2) if m["completed_deals_count"] > 0 else 0.0

        mechanics_revenue.sort(
            key=lambda x: (
                1 if any(v > 0 for v in x["revenue_by_currency"].values()) else 0,
                x["completed_deals_count"],
                x["revenue_by_currency"]["AMD"],
                x["revenue_by_currency"]["USD"],
                x["revenue_by_currency"]["EUR"],
            ),
            reverse=True,
        )

        return {
            "total_revenue": round(total_rev, 2),
            "total_revenue_by_currency": total_revenue_by_currency,
            "total_cost": round(total_cost, 2),
            "total_cost_by_currency": total_cost_by_currency,
            "net_profit": round(net_profit, 2),
            "net_profit_by_currency": net_profit_by_currency,
            "active_volume_by_currency": active_volume_by_currency,
            "margin_percent": round((net_profit / total_rev * 100), 1) if total_rev > 0 else 0,

            # Parts Sales revenue metrics
            "parts_sales_revenue": round(parts_rev, 2),
            "parts_sales_cost": round(parts_cost, 2),
            "parts_sales_profit": round(parts_profit, 2),
            "parts_sales_margin": round((parts_profit / parts_rev * 100), 1) if parts_rev > 0 else 0,
            "parts_sales_count": len(parts_deals),
            "parts_sales_completed_count": len(parts_completed),
            "parts_sales_active_count": len(parts_active),
            "parts_sales_active_volume": round(sum(_to_float(d.get("amount")) for d in parts_active), 2),

            # Service revenue metrics
            "service_revenue": round(service_rev, 2),
            "service_cost": round(service_cost, 2),
            "service_profit": round(service_profit, 2),
            "service_margin": round((service_profit / service_rev * 100), 1) if service_rev > 0 else 0,
            "service_deals_count": len(service_deals),
            "service_completed_count": len(service_completed),
            "service_active_count": len(service_active),
            "service_active_volume": round(sum(_to_float(d.get("amount")) for d in service_active), 2),
            "service_by_stage": service_by_stage,

            # Machinery Sales metrics
            "sales_revenue": round(sales_rev, 2),
            "sales_cost": round(sales_cost, 2),
            "sales_profit": round(sales_profit, 2),
            "sales_margin": round((sales_profit / sales_rev * 100), 1) if sales_rev > 0 else 0,
            "sales_deals_count": len(sales_deals),
            "sales_completed_count": len(sales_completed),
            "sales_active_count": len(sales_active),
            "sales_active_volume": round(sum(_to_float(d.get("amount")) for d in sales_active), 2),
            "sales_analytics": sales_analytics,

            "completed_count": len(completed),
            "avg_deal": round(total_rev / len(completed), 2) if completed else 0,
            "active_deals_count": len(active),
            "total_deals_count": len(deals),
            "active_deals_volume": round(sum(_to_float(d.get("amount")) for d in active), 2),
            "total_clients": len(clients),
            "total_equipment": len(equipment),
            "total_parts": len(parts),
            "total_tasks": len(tasks),
            "total_users": len(users),
            "low_stock_parts": low_stock,
            "critical_parts": critical_list[:100],
            "mechanics_revenue": mechanics_revenue,
            "inventory_cost": round(inv_cost, 2),
            "inventory_retail": round(inv_retail, 2),
            "overdue_tasks": overdue,
            "deals_by_stage": stages,
            "recent_deals": recent,
            "top_clients": top_clients,
            "sales_top_clients": sales_top_clients,
            "monthly_data": monthly_data,
            "sales_monthly_data": sales_monthly_data,
            "available_years": available_years,
            "selected_year": str(filter_year) if filter_year is not None else "all",
            "selected_month": f"{filter_month:02d}" if filter_month is not None else "all"
        }

# ==================== DUMP & RESTORE ====================

BACKUP_TABLES = [
    "schema_migrations",
    "settings",
    "users",
    "clients",
    "equipment",
    "parts",
    "deals",
    "deal_parts",
    "tasks",
    "stock_movements",
    "whatsapp_logs",
]

def _database_connection():
    if psycopg is None:
        raise RuntimeError("Для SQL-бэкапа требуется пакет psycopg[binary]")
    database_url = get_database_url()
    if not database_url:
        raise RuntimeError("DATABASE_URL или DATABASE_DB_URL не настроен")
    return psycopg.connect(database_url)


def dump_postgres_sql() -> str:
    """Create a portable SQL backup containing the schema and all CRM data."""
    if psycopg_sql is None:
        raise RuntimeError("Для SQL-бэкапа требуется пакет psycopg[binary]")

    schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
    with open(schema_path, "r", encoding="utf-8") as schema_file:
        schema = schema_file.read()

    lines = [
        "-- Specmash CRM PostgreSQL backup",
        "-- Generated by the application; restore only on a trusted database.",
        f"-- Exported at: {datetime.now().isoformat(timespec='seconds')}",
        "BEGIN;",
        schema,
        "",
        "-- Replace CRM data while preserving the database itself.",
        "TRUNCATE TABLE public.whatsapp_logs, public.stock_movements, public.tasks, "
        "public.deal_parts, public.deals, public.parts, public.equipment, public.clients, "
        "public.users, public.settings, public.schema_migrations RESTART IDENTITY CASCADE;",
    ]

    with _database_connection() as connection:
        with connection.cursor() as cursor:
            for table in BACKUP_TABLES:
                cursor.execute(
                    psycopg_sql.SQL("SELECT * FROM public.{}").format(
                        psycopg_sql.Identifier(table)
                    )
                )
                rows = cursor.fetchall()
                columns = [column.name for column in cursor.description]
                if not rows:
                    continue

                column_sql = psycopg_sql.SQL(", ").join(
                    psycopg_sql.Identifier(column) for column in columns
                ).as_string(connection)
                for row in rows:
                    values_sql = psycopg_sql.SQL(", ").join(
                        psycopg_sql.Literal(value) for value in row
                    ).as_string(connection)
                    lines.append(
                        f"INSERT INTO public.{psycopg_sql.Identifier(table).as_string(connection)} "
                        f"({column_sql}) VALUES ({values_sql});"
                    )

    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def restore_postgres_sql(sql_dump: str) -> Dict[str, Any]:
    """Restore an application-generated SQL backup atomically."""
    if not sql_dump.startswith("-- Specmash CRM PostgreSQL backup"):
        raise ValueError("Неверный формат: нужен SQL-бэкап Specmash CRM")
    if len(sql_dump) > 50 * 1024 * 1024:
        raise ValueError("SQL-бэкап слишком большой (максимум 50 МБ)")

    # Older exports contained setval() statements for integer IDs that are
    # assigned by the application and therefore have no PostgreSQL sequence.
    # Data rows already include their IDs, so these statements are unnecessary.
    sql_dump = re.sub(
        r"(?m)^\s*SELECT\s+setval\s*\([^;]*\);\s*$",
        "",
        sql_dump,
    )
    # Supabase-only privilege statements reference roles that do not exist
    # in a standalone PostgreSQL installation.
    sql_dump = re.sub(
        r"(?ms)^\s*(?:REVOKE|GRANT)\b.*?;\s*$",
        "",
        sql_dump,
    )

    with _database_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql_dump)
    return {"format": "postgresql", "restored": True}

def dump_all_data() -> Dict[str, Any]:
    with get_database_client() as client:
        data = {}
        for table in ["settings", "users", "clients", "equipment", "parts", "deals", "deal_parts", "tasks", "stock_movements"]:
            r = client.get(f"/{table}", params={"select": "*"})
            data[table] = r.json() if r.status_code == 200 else []
        return data

def restore_all_data(data: Dict[str, Any]) -> Dict[str, Any]:
    with get_database_client() as client:
        counts = {}
        headers = {"Prefer": "resolution=merge-duplicates"}
        for table in ["settings", "users", "clients", "equipment", "parts", "deals", "deal_parts", "tasks", "stock_movements"]:
            if table in data and isinstance(data[table], list) and data[table]:
                r = client.post(f"/{table}", json=data[table], headers=headers)
                counts[table] = len(data[table]) if r.status_code in (200, 201) else 0
        return counts


# ==================== TOP SOLD PARTS & EQUIPMENT HISTORY & PERMISSIONS & WHATSAPP ====================

def get_top_sold_parts(limit: int = 10, year: Optional[str] = None, month: Optional[str] = None) -> List[Dict[str, Any]]:
    if not DATABASE_READY:
        return []
    with get_database_client() as client:
        dpr = client.get("/deal_parts", params={"select": "deal_id,part_id,quantity,selling_price"})
        parts_r = client.get("/parts", params={"select": "id,sku,name,category,quantity,selling_price,min_threshold"})
        if parts_r.status_code != 200:
            return []

        filter_year: Optional[int] = int(year) if (year and str(year).strip().isdigit()) else None
        filter_month: Optional[int] = int(month) if (month and str(month).strip().isdigit() and 1 <= int(month) <= 12) else None

        allowed_deal_ids: Optional[set] = None
        if filter_year is not None or filter_month is not None:
            deals_r = client.get("/deals", params={"select": "id,stage,created_at,completed_at"})
            closed_stages = ("completed", "ready", "invoiced", "paid", "issued", "closed", "parts_paid", "parts_shipped", "sales_delivered")
            allowed_deal_ids = set()
            if deals_r.status_code == 200:
                for d in deals_r.json() or []:
                    yr, mo = _extract_deal_year_month(d, closed_stages)
                    if filter_year is not None and yr != filter_year:
                        continue
                    if filter_month is not None and mo != filter_month:
                        continue
                    if d.get("id") is not None:
                        allowed_deal_ids.add(int(d["id"]))

        parts_map = {int(p["id"]): p for p in (parts_r.json() or []) if p.get("id") is not None}
        sales_agg: Dict[int, Dict[str, Any]] = {}

        if dpr.status_code == 200:
            for dp in dpr.json() or []:
                pid_raw = dp.get("part_id")
                if pid_raw is None:
                    continue
                if allowed_deal_ids is not None:
                    did = dp.get("deal_id")
                    if did is None or int(did) not in allowed_deal_ids:
                        continue
                pid = int(pid_raw)
                qty = _to_float(dp.get("quantity"), 0.0)
                price = _to_float(dp.get("selling_price"), 0.0)
                if price <= 0 and pid in parts_map:
                    price = _to_float(parts_map[pid].get("selling_price"), 0.0)
                if pid not in sales_agg:
                    sales_agg[pid] = {"sold_count": 0.0, "total_revenue": 0.0}
                sales_agg[pid]["sold_count"] += qty
                sales_agg[pid]["total_revenue"] += float(qty) * price

        results = []
        for pid, p in parts_map.items():
            agg = sales_agg.get(pid, {"sold_count": 0.0, "total_revenue": 0.0})
            unit_price = round(_to_float(p.get("selling_price"), 0.0), 2)
            cur_stock = _norm_qty(p.get("quantity"), 0.0)
            results.append({
                "part_id": pid,
                "sku": p.get("sku") or f"P-{pid}",
                "name": p.get("name") or f"Запчасть #{pid}",
                "category": p.get("category") or "Запчасти",
                "current_stock": cur_stock,
                "sold_count": _norm_qty(agg["sold_count"], 0.0),
                "total_revenue": round(float(agg["total_revenue"]), 2),
                "unit_price": unit_price
            })

        results.sort(key=lambda x: (x["sold_count"], x["total_revenue"], x["unit_price"]), reverse=True)
        return results[:max(1, int(limit or 10))]

def get_top_sold_sales_equipment(
    limit: int = 10,
    category: Optional[str] = None,
    year: Optional[str] = None,
    month: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Aggregates Sales Dept equipment sales statistics by individual model/position and by category
    (Строительная и коммунальная техника / Сельскохозяйственная техника), strictly separated by currency (AMD/USD/EUR).
    """
    empty_cats = {
        "all": {
            "label": "Вся спецтехника",
            "sold_units": 0,
            "deals_count": 0,
            "active_units": 0,
            "models_count": 0,
            "revenue_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
        },
        "construction": {
            "label": "Строительная и коммунальная техника",
            "sold_units": 0,
            "deals_count": 0,
            "active_units": 0,
            "models_count": 0,
            "revenue_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
        },
        "agriculture": {
            "label": "Сельскохозяйственная техника",
            "sold_units": 0,
            "deals_count": 0,
            "active_units": 0,
            "models_count": 0,
            "revenue_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
        },
    }
    if not DATABASE_READY:
        return {"items": [], "categories": empty_cats, "total_models": 0}

    with get_database_client() as client:
        _ensure_sales_equipment_table(client)
        eq_r = client.get("/sales_equipment", params={"select": "*", "order": "id.desc"})
        raw_catalog = eq_r.json() if eq_r.status_code == 200 else []
        catalog_items = [_enrich_sales_equipment_vat(row) for row in raw_catalog]

        deals_r = client.get("/deals", params={"select": "id,title,stage,amount,description,created_at,completed_at", "order": "id.desc"})
        raw_deals = deals_r.json() if deals_r.status_code == 200 else []

        closed_stages = ("completed", "ready", "invoiced", "paid", "issued", "closed", "parts_paid", "parts_shipped", "sales_delivered")
        filter_year: Optional[int] = int(year) if (year and str(year).strip().isdigit()) else None
        filter_month: Optional[int] = int(month) if (month and str(month).strip().isdigit() and 1 <= int(month) <= 12) else None

        def _cat_key(cat_name: str) -> str:
            return "agriculture" if normalize_sales_equipment_category(cat_name) == "Сельскохозяйственная техника" else "construction"

        catalog_by_id: Dict[int, Dict[str, Any]] = {}
        catalog_by_name: Dict[str, Dict[str, Any]] = {}
        items_agg: Dict[str, Dict[str, Any]] = {}

        for item in catalog_items:
            cid = int(item["id"])
            cat_label = normalize_sales_equipment_category(item.get("category"))
            ck = _cat_key(cat_label)
            catalog_by_id[cid] = item
            nm_low = (item.get("name") or "").strip().lower()
            if nm_low and nm_low not in catalog_by_name:
                catalog_by_name[nm_low] = item
            key = f"cat_{cid}"
            items_agg[key] = {
                "sales_equipment_id": cid,
                "sku_code": item.get("sku_code") or f"EQ-{cid}",
                "name": item.get("name") or f"Модель #{cid}",
                "category": cat_label,
                "category_key": ck,
                "catalog_price": round(_to_float(item.get("selling_price"), 0.0), 2),
                "catalog_currency": item.get("currency") or "AMD",
                "sold_count": 0.0,
                "deals_count": 0,
                "active_count": 0.0,
                "revenue_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                "last_sold_at": "",
                "_deal_ids": set(),
            }

        cat_deal_sets: Dict[str, set] = {"all": set(), "construction": set(), "agriculture": set()}
        categories = {
            k: {
                **v,
                "revenue_by_currency": dict(v["revenue_by_currency"]),
            }
            for k, v in empty_cats.items()
        }

        def _ensure_custom_agg(name_val: str, cat_label: str) -> str:
            clean_nm = (name_val or "Спецтехника").strip()
            ck = _cat_key(cat_label)
            key = f"custom_{clean_nm.lower()}"
            if key not in items_agg:
                items_agg[key] = {
                    "sales_equipment_id": None,
                    "sku_code": "—",
                    "name": clean_nm,
                    "category": normalize_sales_equipment_category(cat_label),
                    "category_key": ck,
                    "catalog_price": 0.0,
                    "catalog_currency": "AMD",
                    "sold_count": 0.0,
                    "deals_count": 0,
                    "active_count": 0.0,
                    "revenue_by_currency": {"AMD": 0.0, "USD": 0.0, "EUR": 0.0},
                    "last_sold_at": "",
                    "_deal_ids": set(),
                }
            return key

        for d in raw_deals:
            raw_desc = d.get("description") or ""
            _, dtype, _, outcome = parse_deal_description(raw_desc, d.get("title") or "")
            if dtype != "sales":
                continue
            stage_norm = str(d.get("stage") or "").strip().lower()
            if outcome == "failed" or stage_norm == "cancelled":
                continue

            if filter_year is not None or filter_month is not None:
                yr, mo = _extract_deal_year_month(d, closed_stages)
                if filter_year is not None and yr != filter_year:
                    continue
                if filter_month is not None and mo != filter_month:
                    continue

            is_completed = stage_norm in closed_stages
            deal_id = int(d["id"]) if d.get("id") is not None else 0
            deal_amt = _to_float(d.get("amount"), 0.0)
            s_eq_id, s_eq_name = extract_deal_sales_equipment(raw_desc)
            s_extra = extract_deal_sales_extra(raw_desc)
            curr = str(s_extra.get("currency") or "AMD").strip().upper()
            if curr not in ("AMD", "USD", "EUR"):
                curr = "AMD"
            deal_date = str(d.get("completed_at") or d.get("created_at") or "")
            s_items = s_extra.get("sales_items") or []

            resolved_lines: List[tuple[str, float, float, str]] = []
            if s_items:
                raw_sub = sum(_to_float(it.get("price"), 0.0) * _to_float(it.get("quantity"), 1.0) for it in s_items)
                for it in s_items:
                    it_qty = float(_norm_qty(it.get("quantity"), 1.0))
                    if it_qty <= 0:
                        it_qty = 1.0
                    if raw_sub > 0:
                        it_share = deal_amt * ((_to_float(it.get("price"), 0.0) * it_qty) / raw_sub)
                    else:
                        it_share = deal_amt / len(s_items)

                    it_se_id = it.get("sales_equipment_id")
                    it_name = str(it.get("name") or "").strip()
                    matched_cat_item = None
                    if it_se_id is not None and str(it_se_id).isdigit() and int(it_se_id) in catalog_by_id:
                        matched_cat_item = catalog_by_id[int(it_se_id)]
                    elif it_name and it_name.lower() in catalog_by_name:
                        matched_cat_item = catalog_by_name[it_name.lower()]

                    if matched_cat_item:
                        agg_key = f"cat_{int(matched_cat_item['id'])}"
                        ck = items_agg[agg_key]["category_key"]
                    else:
                        cat_label = normalize_sales_equipment_category(it.get("category") or it_name)
                        agg_key = _ensure_custom_agg(it_name or d.get("title") or f"Сделка #{deal_id}", cat_label)
                        ck = items_agg[agg_key]["category_key"]
                    resolved_lines.append((agg_key, it_qty, it_share, ck))
            else:
                matched_cat_item = None
                if s_eq_id is not None and int(s_eq_id) in catalog_by_id:
                    matched_cat_item = catalog_by_id[int(s_eq_id)]
                elif s_eq_name and s_eq_name.strip().lower() in catalog_by_name:
                    matched_cat_item = catalog_by_name[s_eq_name.strip().lower()]

                if matched_cat_item:
                    agg_key = f"cat_{int(matched_cat_item['id'])}"
                    ck = items_agg[agg_key]["category_key"]
                else:
                    fallback_name = (s_eq_name or d.get("title") or f"Сделка #{deal_id}").strip()
                    cat_label = normalize_sales_equipment_category(fallback_name)
                    agg_key = _ensure_custom_agg(fallback_name, cat_label)
                    ck = items_agg[agg_key]["category_key"]
                resolved_lines.append((agg_key, 1.0, deal_amt, ck))

            for agg_key, qty_val, rev_share, ck in resolved_lines:
                entry = items_agg[agg_key]
                if is_completed:
                    entry["sold_count"] += qty_val
                    entry["revenue_by_currency"][curr] += rev_share
                    if deal_id:
                        entry["_deal_ids"].add(deal_id)
                        cat_deal_sets["all"].add(deal_id)
                        cat_deal_sets[ck].add(deal_id)
                    if deal_date and (not entry["last_sold_at"] or deal_date > entry["last_sold_at"]):
                        entry["last_sold_at"] = deal_date
                    categories["all"]["sold_units"] += qty_val
                    categories[ck]["sold_units"] += qty_val
                    categories["all"]["revenue_by_currency"][curr] += rev_share
                    categories[ck]["revenue_by_currency"][curr] += rev_share
                else:
                    entry["active_count"] += qty_val
                    categories["all"]["active_units"] += qty_val
                    categories[ck]["active_units"] += qty_val

        # Finalize category summaries
        for ck in ("all", "construction", "agriculture"):
            categories[ck]["sold_units"] = _norm_qty(categories[ck]["sold_units"], 0.0)
            categories[ck]["active_units"] = _norm_qty(categories[ck]["active_units"], 0.0)
            categories[ck]["deals_count"] = len(cat_deal_sets[ck])
            categories[ck]["revenue_by_currency"] = {
                c_k: round(c_v, 2) for c_k, c_v in categories[ck]["revenue_by_currency"].items()
            }
            if ck == "all":
                categories[ck]["models_count"] = len(items_agg)
            else:
                categories[ck]["models_count"] = sum(1 for v in items_agg.values() if v["category_key"] == ck)

        # Normalize requested category filter
        cat_filter = str(category or "all").strip().lower()
        if cat_filter in ("строительная", "строительная и коммунальная техника"):
            cat_filter = "construction"
        elif cat_filter in ("сельхоз", "сельскохозяйственная техника"):
            cat_filter = "agriculture"
        elif cat_filter not in ("all", "construction", "agriculture"):
            cat_filter = "all"

        results = []
        for entry in items_agg.values():
            if cat_filter != "all" and entry["category_key"] != cat_filter:
                continue
            rev_bc = {c_k: round(c_v, 2) for c_k, c_v in entry["revenue_by_currency"].items()}
            results.append({
                "sales_equipment_id": entry["sales_equipment_id"],
                "sku_code": entry["sku_code"],
                "name": entry["name"],
                "category": entry["category"],
                "category_key": entry["category_key"],
                "catalog_price": entry["catalog_price"],
                "catalog_currency": entry["catalog_currency"],
                "sold_count": _norm_qty(entry["sold_count"], 0.0),
                "deals_count": len(entry["_deal_ids"]),
                "active_count": _norm_qty(entry["active_count"], 0.0),
                "revenue_by_currency": rev_bc,
                "last_sold_at": entry["last_sold_at"],
            })

        results.sort(
            key=lambda x: (
                float(x["sold_count"]),
                int(x["deals_count"]),
                float(x["revenue_by_currency"]["USD"]),
                float(x["revenue_by_currency"]["EUR"]),
                float(x["revenue_by_currency"]["AMD"]),
                float(x["active_count"]),
            ),
            reverse=True,
        )
        return {
            "items": results[:max(1, int(limit or 10))],
            "categories": categories,
            "total_models": len(results),
        }

def get_equipment_history(eq_id: int) -> Dict[str, Any]:
    if not DATABASE_READY:
        return {"equipment_id": eq_id, "deals": [], "parts": [], "total_deals": 0, "total_spent": 0.0, "total_parts_count": 0}
    with get_database_client() as client:
        r = client.get("/deals", params={"equipment_id": f"eq.{eq_id}", "select": "*,clients(name,company,phone)", "order": "created_at.desc"})
        deals_raw = r.json() if r.status_code == 200 else []
        deals = []
        deal_ids = []
        total_spent = 0.0

        for d in deals_raw:
            cl = d.get("clients") or {}
            item = dict(d)
            item.pop("clients", None)
            clean_desc, dtype, stype, outcome = parse_deal_description(d.get("description") or "", d.get("title") or "")
            item["description"] = clean_desc
            item["deal_type"] = dtype
            item["service_type"] = stype
            item["closing_outcome"] = outcome
            item["client_name"] = cl.get("name", "")
            item["client_company"] = cl.get("company", "")
            item["client_phone"] = cl.get("phone", "")
            deals.append(item)
            deal_ids.append(str(d.get("id")))
            total_spent += float(d.get("amount") or 0.0)

        parts = []
        if deal_ids:
            dpr = client.get("/deal_parts", params={"deal_id": f"in.({','.join(deal_ids)})", "select": "*,parts(sku,name,category)"})
            if dpr.status_code == 200:
                for dp in dpr.json():
                    p = dp.get("parts") or {}
                    deal_obj = next((dl for dl in deals if dl.get("id") == dp.get("deal_id")), None)
                    parts.append({
                        "deal_part_id": dp.get("id"),
                        "deal_id": dp.get("deal_id"),
                        "deal_title": deal_obj.get("title", f"Наряд #{dp.get('deal_id')}") if deal_obj else f"Наряд #{dp.get('deal_id')}",
                        "date": deal_obj.get("created_at", "") if deal_obj else "",
                        "part_id": dp.get("part_id"),
                        "sku": p.get("sku") or f"P-{dp.get('part_id')}",
                        "name": p.get("name") or f"Запчасть #{dp.get('part_id')}",
                        "category": p.get("category") or "Запчасти",
                        "quantity": dp.get("quantity") or 1,
                        "purchase_price": float(dp.get("purchase_price") or 0.0),
                        "selling_price": float(dp.get("selling_price") or 0.0),
                        "total_price": float(dp.get("selling_price") or 0.0) * float(dp.get("quantity") or 1)
                    })

        return {
            "equipment_id": eq_id,
            "deals": deals,
            "parts": parts,
            "total_deals": len(deals),
            "total_spent": total_spent,
            "total_parts_count": sum(p["quantity"] for p in parts)
        }

DEFAULT_ROLE_PERMISSIONS = {
    "admin": {
        "dashboard": True, "deals_sto": True, "deals_parts": True, "deals_sales": True,
        "warehouse": True, "equipment": True, "sales_catalog": True, "clients": True, "tasks": True,
        "marketing": True, "users": True, "export": True, "settings": True,
        "can_delete_deals": True, "can_edit_closed_deals": True,
        "can_view_revenue": True, "can_edit_tasks": True
    },
    "moderator": {
        "dashboard": True, "deals_sto": True, "deals_parts": True, "deals_sales": False,
        "warehouse": True, "equipment": True, "sales_catalog": False, "clients": True, "tasks": True,
        "marketing": True, "users": False, "export": True, "settings": False,
        "can_delete_deals": False, "can_edit_closed_deals": False,
        "can_view_revenue": True, "can_edit_tasks": False
    },
    "manager": {
        "dashboard": False, "deals_sto": True, "deals_parts": True, "deals_sales": False,
        "warehouse": True, "equipment": True, "sales_catalog": False, "clients": True, "tasks": True,
        "marketing": False, "users": False, "export": False, "settings": False,
        "can_delete_deals": False, "can_edit_closed_deals": False,
        "can_view_revenue": False, "can_edit_tasks": False
    },
    "sales_manager": {
        "dashboard": False, "deals_sto": False, "deals_parts": False, "deals_sales": True,
        "warehouse": False, "equipment": False, "sales_catalog": True, "clients": True, "tasks": True,
        "marketing": True, "users": False, "export": False, "settings": False,
        "can_delete_deals": False, "can_edit_closed_deals": False,
        "can_view_revenue": False, "can_edit_tasks": False
    },
    "mechanic": {
        "dashboard": False, "deals_sto": True, "deals_parts": False, "deals_sales": False,
        "warehouse": True, "equipment": True, "sales_catalog": False, "clients": False, "tasks": True,
        "marketing": False, "users": False, "export": False, "settings": False,
        "can_delete_deals": False, "can_edit_closed_deals": False,
        "can_view_revenue": False, "can_edit_tasks": False
    }
}

def get_user_permissions(user_id: int, role: str = "mechanic") -> Dict[str, Any]:
    base_perms = dict(DEFAULT_ROLE_PERMISSIONS.get(role, DEFAULT_ROLE_PERMISSIONS["mechanic"]))
    if role == "admin":
        for k in base_perms:
            base_perms[k] = True
        return base_perms
    if not DATABASE_READY:
        return base_perms
    with get_database_client() as client:
        r = client.get("/settings", params={"key": f"eq.user_perms_{user_id}"})
        if r.status_code == 200 and r.json():
            val = r.json()[0].get("value")
            if val:
                try:
                    custom = json.loads(val) if isinstance(val, str) else val
                    if isinstance(custom, dict):
                        base_perms.update(custom)
                        if "sales_catalog" not in custom and "deals_sales" in custom:
                            base_perms["sales_catalog"] = bool(custom["deals_sales"])
                except Exception:
                    pass
    return base_perms

def user_has_permission(user_id: Optional[int], role: str, perm_key: str) -> bool:
    if (role or "").strip().lower() == "admin":
        return True
    if user_id and int(user_id) > 0:
        perms = get_user_permissions(int(user_id), role or "mechanic")
        return bool(perms.get(perm_key, False))
    defaults = DEFAULT_ROLE_PERMISSIONS.get((role or "mechanic").strip().lower(), DEFAULT_ROLE_PERMISSIONS["mechanic"])
    return bool(defaults.get(perm_key, False))

def save_user_permissions(user_id: int, permissions: Dict[str, Any]) -> Dict[str, Any]:
    save_setting(f"user_perms_{user_id}", json.dumps(permissions, ensure_ascii=False))
    return {"user_id": user_id, "permissions": permissions, "message": "Права доступа сотрудника сохранены"}

DEFAULT_WHATSAPP_VERIFY_TOKEN = "specmash_wa_webhook_verify"
WHATSAPP_GRAPH_API_VERSION = "v25.0"

def normalize_whatsapp_phone(phone: Any) -> str:
    """Strip spaces, brackets, dashes, plus signs and any non-digit symbols (e.g. '+374 (91) 84-84-04' -> '37491848404')."""
    return re.sub(r'\D', '', str(phone or ''))

def get_whatsapp_verify_token() -> str:
    settings = get_settings()
    token = (settings.get("whatsapp_verify_token") or "").strip()
    return token or DEFAULT_WHATSAPP_VERIFY_TOKEN

def test_whatsapp_connection() -> Dict[str, Any]:
    settings = get_settings()
    phone_id = (settings.get("whatsapp_phone_number_id") or "").strip()
    token = (settings.get("whatsapp_access_token") or "").strip()
    if not phone_id or not token or token == "EAAGdummyTokenTest" or phone_id == "1234567890":
        return {
            "success": False,
            "error": "Укажите реальные Phone Number ID и Permanent Access Token и сохраните настройки."
        }
    url = f"https://graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}/{phone_id}"
    headers = {"Authorization": "Bearer " + token}
    try:
        with httpx.Client(timeout=15.0) as http_client:
            resp = http_client.get(url, headers=headers, params={"fields": "display_phone_number,verified_name,quality_rating"})
            if resp.status_code == 200:
                data = resp.json() if resp.text else {}
                return {
                    "success": True,
                    "api_version": WHATSAPP_GRAPH_API_VERSION,
                    "phone_number_id": phone_id,
                    "display_phone_number": data.get("display_phone_number") or "",
                    "verified_name": data.get("verified_name") or "",
                    "quality_rating": data.get("quality_rating") or "",
                    "message": f"Соединение с Meta Graph API {WHATSAPP_GRAPH_API_VERSION} успешно ({data.get('verified_name') or data.get('display_phone_number') or phone_id})"
                }
            return {
                "success": False,
                "error": f"HTTP {resp.status_code}: {resp.text}"
            }
    except Exception as e:
        return {"success": False, "error": str(e)}

def _parse_json_safe(resp) -> Any:
    try:
        return resp.json() if resp.text else {}
    except Exception:
        return {"raw_text": resp.text}

def get_whatsapp_subscribed_apps(waba_id: Optional[str] = None) -> Dict[str, Any]:
    settings = get_settings()
    eff_waba = str(waba_id or settings.get("whatsapp_waba_id") or "").strip()
    token = (settings.get("whatsapp_access_token") or "").strip()
    if not eff_waba:
        return {"success": False, "error": "Укажите WhatsApp Business Account ID (WABA ID) в настройках."}
    if not token or token == "EAAGdummyTokenTest":
        return {"success": False, "error": "Сохраните реальный Permanent Access Token в настройках WhatsApp."}

    url = f"https://graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}/{eff_waba}/subscribed_apps"
    headers = {"Authorization": "Bearer " + token}
    try:
        with httpx.Client(timeout=15.0) as http_client:
            resp = http_client.get(url, headers=headers)
            body = _parse_json_safe(resp)
            return {
                "success": resp.status_code == 200,
                "http_status": resp.status_code,
                "waba_id": eff_waba,
                "url": url,
                "response": body,
                "error": None if resp.status_code == 200 else f"HTTP {resp.status_code}: {resp.text}",
            }
    except Exception as e:
        return {"success": False, "waba_id": eff_waba, "url": url, "error": str(e)}

def subscribe_whatsapp_waba_app(waba_id: Optional[str] = None) -> Dict[str, Any]:
    """Force-subscribe the Meta App to the WABA via POST /{waba_id}/subscribed_apps, then verify with GET."""
    settings = get_settings()
    eff_waba = str(waba_id or settings.get("whatsapp_waba_id") or "").strip()
    token = (settings.get("whatsapp_access_token") or "").strip()
    if not eff_waba:
        return {"success": False, "error": "Укажите WhatsApp Business Account ID (WABA ID) в настройках."}
    if not token or token == "EAAGdummyTokenTest":
        return {"success": False, "error": "Сохраните реальный Permanent Access Token в настройках WhatsApp."}

    url = f"https://graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}/{eff_waba}/subscribed_apps"
    headers = {"Authorization": "Bearer " + token}
    try:
        with httpx.Client(timeout=15.0) as http_client:
            post_resp = http_client.post(url, headers=headers)
            post_body = _parse_json_safe(post_resp)
            get_resp = http_client.get(url, headers=headers)
            get_body = _parse_json_safe(get_resp)
            ok = post_resp.status_code in (200, 201) and bool(isinstance(post_body, dict) and post_body.get("success", True))
            return {
                "success": ok,
                "waba_id": eff_waba,
                "url": url,
                "post_http_status": post_resp.status_code,
                "post_response": post_body,
                "get_http_status": get_resp.status_code,
                "get_response": get_body,
                "error": None if ok else f"POST HTTP {post_resp.status_code}: {post_resp.text}",
            }
    except Exception as e:
        return {"success": False, "waba_id": eff_waba, "url": url, "error": str(e)}

def get_whatsapp_webhook_logs() -> List[Dict[str, Any]]:
    settings = get_settings()
    raw = settings.get("whatsapp_webhook_logs_json") or "[]"
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []

def log_whatsapp_webhook_request(
    method: str,
    path: str,
    status_code: int = 200,
    summary: str = "",
    payload: Any = None,
) -> None:
    try:
        logs = get_whatsapp_webhook_logs()
        entry = {
            "received_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "method": str(method or "POST").upper(),
            "path": str(path or "/api/marketing/whatsapp/webhook"),
            "status_code": int(status_code),
            "summary": str(summary or ""),
            "payload": payload,
        }
        logs.insert(0, entry)
        save_setting("whatsapp_webhook_logs_json", json.dumps(logs[:50], ensure_ascii=False))
    except Exception:
        pass

def send_whatsapp_message(
    to_phone: str,
    message_text: str = "",
    template_name: Optional[str] = None,
    template_language: str = "ru",
    template_params: Optional[List[str]] = None,
    message_type: Optional[str] = None,
    header_image_url: Optional[str] = None,
) -> Dict[str, Any]:
    settings = get_settings()
    phone_id = (settings.get("whatsapp_phone_number_id") or "").strip()
    token = (settings.get("whatsapp_access_token") or "").strip()
    clean_phone = normalize_whatsapp_phone(to_phone)

    tpl_name = str(template_name or "").strip()
    tpl_lang = str(template_language or "ru").strip() or "ru"
    clean_header_img = str(header_image_url or "").strip()
    eff_type = str(message_type or "").strip().lower()
    if eff_type not in ("template", "text"):
        eff_type = "template" if tpl_name else "text"

    clean_params: List[str] = []
    if isinstance(template_params, list):
        for p in template_params:
            s_val = str(p if p is not None else "").strip()
            if s_val:
                clean_params.append(s_val)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if eff_type == "template":
        tpl_extras = []
        if clean_header_img:
            tpl_extras.append("📷 Фото")
        if clean_params:
            tpl_extras.append(f"Параметры: {', '.join(clean_params)}")
        display_text = f"[Шаблон: {tpl_name} ({tpl_lang})]" + (f" {' • '.join(tpl_extras)}" if tpl_extras else "")
    else:
        display_text = str(message_text or "")
    log_entry: Dict[str, Any] = {
        "phone": str(to_phone or ""),
        "clean_phone": clean_phone,
        "text": display_text,
        "message_type": eff_type,
        "template": tpl_name or None,
        "template_language": tpl_lang if eff_type == "template" else None,
        "template_params": clean_params if (eff_type == "template" and clean_params) else [],
        "header_image_url": clean_header_img if (eff_type == "template" and clean_header_img) else None,
        "wamid": "",
        "wa_id": "",
        "sent_at": now_str,
        "updated_at": now_str,
        "status": "pending",
        "error_code": None,
        "detail": ""
    }

    if not clean_phone or len(clean_phone) < 7:
        log_entry["status"] = "failed"
        log_entry["detail"] = f"Некорректный номер телефона: '{to_phone}' (после очистки: '{clean_phone}')"
        save_whatsapp_log(log_entry)
        return {"success": False, "simulated": False, "status": "failed", "error": log_entry["detail"], "log": log_entry}

    if eff_type == "template":
        if not tpl_name:
            log_entry["status"] = "failed"
            log_entry["detail"] = "Не указано имя шаблона Meta (template.name)"
            save_whatsapp_log(log_entry)
            return {"success": False, "simulated": False, "status": "failed", "error": log_entry["detail"], "log": log_entry}

        template_obj: Dict[str, Any] = {
            "name": tpl_name,
            "language": {"code": tpl_lang},
        }
        components: List[Dict[str, Any]] = []
        if clean_header_img:
            components.append({
                "type": "header",
                "parameters": [
                    {
                        "type": "image",
                        "image": {
                            "link": clean_header_img,
                        },
                    }
                ],
            })
        if clean_params:
            components.append({
                "type": "body",
                "parameters": [{"type": "text", "text": p} for p in clean_params],
            })
        # Only include components when header image or body variables are provided
        if components:
            template_obj["components"] = components

        payload: Dict[str, Any] = {
            "messaging_product": "whatsapp",
            "to": clean_phone,
            "type": "template",
            "template": template_obj,
        }
    else:
        body_text = str(message_text or "").strip()
        if not body_text:
            log_entry["status"] = "failed"
            log_entry["detail"] = "Пустой текст сообщения (type: text)"
            save_whatsapp_log(log_entry)
            return {"success": False, "simulated": False, "status": "failed", "error": log_entry["detail"], "log": log_entry}
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": clean_phone,
            "type": "text",
            "text": {"preview_url": False, "body": body_text},
        }

    if not phone_id or not token or token == "EAAGdummyTokenTest" or phone_id == "1234567890":
        log_entry["status"] = "simulated"
        log_entry["detail"] = f"Режим симуляции ({eff_type}): настройте WhatsApp Cloud API в разделе 'Маркетинг'"
        save_whatsapp_log(log_entry)
        return {"success": True, "simulated": True, "status": "simulated", "payload": payload, "log": log_entry}

    url = f"https://graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}/{phone_id}/messages"
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    }
    try:
        with httpx.Client(timeout=15.0) as http_client:
            resp = http_client.post(url, headers=headers, json=payload)
            if resp.status_code in (200, 201):
                resp_data = {}
                try:
                    resp_data = resp.json() if resp.text else {}
                except Exception:
                    resp_data = {}
                wamid = ""
                wa_id = ""
                msgs = resp_data.get("messages")
                if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
                    wamid = str(msgs[0].get("id") or "")
                contacts = resp_data.get("contacts")
                if isinstance(contacts, list) and contacts and isinstance(contacts[0], dict):
                    wa_id = str(contacts[0].get("wa_id") or "")

                # HTTP 200 means Meta accepted the request into queue (real delivery comes via Webhook)
                log_entry["status"] = "accepted"
                log_entry["wamid"] = wamid
                log_entry["wa_id"] = wa_id
                summary_parts = ["HTTP 200 Accepted"]
                if wa_id:
                    summary_parts.append(f"wa_id={wa_id}")
                if wamid:
                    summary_parts.append(f"id={wamid}")
                log_entry["detail"] = " | ".join(summary_parts)
                save_whatsapp_log(log_entry)
                return {
                    "success": True,
                    "simulated": False,
                    "status": "accepted",
                    "wamid": wamid,
                    "wa_id": wa_id,
                    "log": log_entry,
                }
            else:
                err_code = None
                err_detail = f"HTTP {resp.status_code}: {resp.text}"
                try:
                    err_json = resp.json()
                    if isinstance(err_json, dict) and isinstance(err_json.get("error"), dict):
                        eo = err_json["error"]
                        err_code = eo.get("code")
                        msg_parts = [p for p in [eo.get("message"), (eo.get("error_data") or {}).get("details") if isinstance(eo.get("error_data"), dict) else None] if p]
                        if msg_parts:
                            err_detail = f"HTTP {resp.status_code} (code {err_code}): " + " — ".join(str(x) for x in msg_parts)
                except Exception:
                    pass
                log_entry["status"] = "failed"
                log_entry["error_code"] = err_code
                log_entry["detail"] = err_detail
                save_whatsapp_log(log_entry)
                return {"success": False, "simulated": False, "status": "failed", "error": err_detail, "log": log_entry}
    except Exception as e:
        log_entry["status"] = "failed"
        log_entry["detail"] = str(e)
        save_whatsapp_log(log_entry)
        return {"success": False, "simulated": False, "status": "failed", "error": str(e), "log": log_entry}

def get_whatsapp_logs() -> List[Dict[str, Any]]:
    settings = get_settings()
    raw = settings.get("whatsapp_logs_json") or "[]"
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []

def save_whatsapp_log(entry: Dict[str, Any]) -> None:
    logs = get_whatsapp_logs()
    logs.insert(0, entry)
    logs = logs[:1500]
    save_setting("whatsapp_logs_json", json.dumps(logs, ensure_ascii=False))

def get_whatsapp_template_status_map(template_name: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """
    Build per-phone delivery status summary from WhatsApp logs for a specific template
    (or all messages if template_name is empty).
    Logs are ordered newest-first, so the first seen entry for a phone is its latest status.
    """
    logs = get_whatsapp_logs()
    tpl_key = str(template_name or "").strip().lower()
    per_phone: Dict[str, Dict[str, Any]] = {}
    for entry in logs:
        if not isinstance(entry, dict):
            continue
        entry_tpl = str(entry.get("template") or "").strip().lower()
        if tpl_key and entry_tpl != tpl_key:
            continue
        clean = normalize_whatsapp_phone(entry.get("clean_phone") or entry.get("phone") or "")
        if not clean:
            continue
        st = str(entry.get("status") or "").strip().lower()
        info = per_phone.get(clean)
        if info is None:
            info = {
                "latest_status": st,
                "ever_delivered": False,
                "ever_accepted_or_better": False,
                "last_error_code": entry.get("error_code"),
                "last_detail": str(entry.get("detail") or ""),
                "raw_phone": str(entry.get("phone") or clean),
            }
            per_phone[clean] = info
        if st in ("sent", "delivered", "read"):
            info["ever_delivered"] = True
            info["ever_accepted_or_better"] = True
        elif st == "accepted":
            info["ever_accepted_or_better"] = True
    return per_phone

def select_whatsapp_broadcast_targets(
    recipient_type: str = "all",
    equipment_interest_filter: Optional[str] = "all",
    client_ids: Optional[List[int]] = None,
    template_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Select and deduplicate broadcast recipients with support for failed/not-sent template filters."""
    clients = list_clients()
    rec_type = str(recipient_type or "all").strip().lower()
    interest_filter = str(equipment_interest_filter or "all").strip().lower()
    filter_key = None
    if interest_filter not in ("", "all"):
        norm_filter = normalize_client_interested_equipment_types(interest_filter)
        if norm_filter:
            filter_key = norm_filter[0]

    targets: List[Dict[str, Any]] = []
    if rec_type == "failed_template":
        status_map = get_whatsapp_template_status_map(template_name)
        client_lookup = _build_client_phone_lookup()
        for clean_phone, info in status_map.items():
            # Only retry numbers whose latest attempt failed and that have NOT been sent/delivered/read for this template
            if info.get("latest_status") == "failed" and not info.get("ever_delivered"):
                matched_client = _match_client_by_phone(clean_phone, client_lookup)
                if matched_client:
                    if filter_key and filter_key not in (matched_client.get("interested_equipment_types") or []):
                        continue
                    targets.append(matched_client)
                elif not filter_key:
                    targets.append({
                        "id": None,
                        "name": "Клиент",
                        "company": "",
                        "phone": info.get("raw_phone") or clean_phone,
                    })
    elif rec_type == "not_sent_template":
        status_map = get_whatsapp_template_status_map(template_name)
        excluded_phones = set()
        for clean_phone, info in status_map.items():
            latest = info.get("latest_status") or ""
            # Exclude anyone already sent/delivered/read (or currently accepted waiting for webhook) for this template
            if info.get("ever_delivered") or latest in ("accepted", "sent", "delivered", "read"):
                excluded_phones.add(clean_phone)
        for c in clients:
            raw_p = c.get("phone")
            clean_p = normalize_whatsapp_phone(raw_p)
            if not clean_p:
                continue
            if clean_p in excluded_phones:
                continue
            if filter_key and filter_key not in (c.get("interested_equipment_types") or []):
                continue
            targets.append(c)
    else:
        if rec_type == "all":
            targets = [c for c in clients if c.get("phone")]
        elif rec_type == "active_deals":
            deals = list_deals()
            active_client_ids = {d.get("client_id") for d in deals if d.get("stage") not in ("completed", "ready")}
            targets = [c for c in clients if c.get("id") in active_client_ids and c.get("phone")]
        elif rec_type == "completed_deals":
            deals = list_deals()
            completed_client_ids = {d.get("client_id") for d in deals if d.get("stage") in ("completed", "ready")}
            targets = [c for c in clients if c.get("id") in completed_client_ids and c.get("phone")]
        elif rec_type == "manual" and client_ids:
            selected_ids = set(client_ids)
            targets = [c for c in clients if c.get("id") in selected_ids and c.get("phone")]
        elif rec_type in ("interest_agriculture", "interest_construction"):
            interest_key = "agriculture" if rec_type == "interest_agriculture" else "construction"
            targets = [
                c for c in clients
                if c.get("phone") and interest_key in (c.get("interested_equipment_types") or [])
            ]

        if filter_key:
            targets = [
                c for c in targets
                if filter_key in (c.get("interested_equipment_types") or [])
            ]

    # Deduplicate by normalized digits so the same WhatsApp number is never messaged twice in one run
    deduped: List[Dict[str, Any]] = []
    seen_phones = set()
    for c in targets:
        clean_p = normalize_whatsapp_phone(c.get("phone") or "")
        if not clean_p or clean_p in seen_phones:
            continue
        seen_phones.add(clean_p)
        deduped.append(c)
    return deduped

def get_whatsapp_chats_store() -> Dict[str, Any]:
    """Load persisted WhatsApp chat threads keyed by normalized phone digits."""
    settings = get_settings()
    raw = settings.get("whatsapp_chats_json") or ""
    store: Dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(parsed, dict):
                store = parsed
        except Exception:
            store = {}
    # Seed from legacy whatsapp_incoming_json if chats store is empty
    if not store:
        raw_in = settings.get("whatsapp_incoming_json") or "[]"
        try:
            legacy_in = json.loads(raw_in) if isinstance(raw_in, str) else raw_in
            if isinstance(legacy_in, list) and legacy_in:
                for rec in reversed(legacy_in):
                    if not isinstance(rec, dict):
                        continue
                    phone = normalize_whatsapp_phone(rec.get("from") or "")
                    if not phone:
                        continue
                    ts_str = str(rec.get("received_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    try:
                        ts_val = int(datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S").timestamp())
                    except Exception:
                        ts_val = int(time.time())
                    body = str(rec.get("body") or f"[{rec.get('type') or 'Сообщение'}]")
                    _append_message_to_chat_store(
                        store,
                        phone=phone,
                        direction="in",
                        text=body,
                        msg_type=str(rec.get("type") or "text"),
                        wamid=str(rec.get("wamid") or ""),
                        timestamp_str=ts_str,
                        ts_epoch=ts_val,
                        status="received",
                        increment_unread=True,
                    )
        except Exception:
            pass
    return store

def save_whatsapp_chats_store(store: Dict[str, Any]) -> None:
    if not isinstance(store, dict):
        return
    # Keep at most 120 most recent conversations, 100 messages per conversation
    items = sorted(
        store.items(),
        key=lambda kv: int((kv[1] or {}).get("last_message_ts") or 0),
        reverse=True,
    )[:120]
    trimmed: Dict[str, Any] = {}
    for phone, chat in items:
        if not isinstance(chat, dict):
            continue
        msgs = chat.get("messages") or []
        if isinstance(msgs, list) and len(msgs) > 100:
            chat["messages"] = msgs[-100:]
        trimmed[phone] = chat
    save_setting("whatsapp_chats_json", json.dumps(trimmed, ensure_ascii=False))

def _extract_whatsapp_incoming_text(msg: Dict[str, Any]) -> str:
    msg_type = str(msg.get("type") or "unknown").strip().lower()
    if msg_type == "text" and isinstance(msg.get("text"), dict):
        return str(msg["text"].get("body") or "").strip() or "[Пустое сообщение]"
    if msg_type == "button" and isinstance(msg.get("button"), dict):
        return str(msg["button"].get("text") or msg["button"].get("payload") or "[Кнопка]").strip()
    if msg_type == "interactive" and isinstance(msg.get("interactive"), dict):
        inter = msg["interactive"]
        for k in ("button_reply", "list_reply"):
            if isinstance(inter.get(k), dict):
                title = inter[k].get("title") or inter[k].get("id") or ""
                if title:
                    return str(title).strip()
        return "[Интерактивный ответ]"
    if msg_type in ("image", "video", "document"):
        media_obj = msg.get(msg_type) if isinstance(msg.get(msg_type), dict) else {}
        caption = str(media_obj.get("caption") or "").strip()
        fname = str(media_obj.get("filename") or "").strip()
        labels = {"image": "📷 Изображение", "video": "🎬 Видео", "document": "📄 Документ"}
        prefix = labels.get(msg_type, f"[{msg_type}]")
        if fname:
            prefix = f"{prefix}: {fname}"
        return f"{prefix} — {caption}" if caption else prefix
    if msg_type in ("audio", "voice"):
        return "🎤 Голосовое / аудиосообщение"
    if msg_type == "sticker":
        return "😊 Стикер"
    if msg_type == "location" and isinstance(msg.get("location"), dict):
        loc = msg["location"]
        name = loc.get("name") or loc.get("address") or ""
        lat = loc.get("latitude")
        lng = loc.get("longitude")
        coords = f"{lat}, {lng}" if lat is not None and lng is not None else ""
        return f"📍 Геолокация: {name or coords}".strip()
    if msg_type == "reaction" and isinstance(msg.get("reaction"), dict):
        emoji = msg["reaction"].get("emoji") or ""
        return f"Реакция: {emoji}" if emoji else "Реакция"
    if msg_type == "contacts":
        return "👤 Отправлен контакт"
    return f"[{msg_type}]"

WA_MIME_TO_EXT = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/m4a": ".m4a",
    "audio/amr": ".amr",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/3gpp": ".3gp",
    "video/webm": ".webm",
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "application/zip": ".zip",
}

def _resolve_wa_media_ext(media_type: str, mime_type: str = "", original_filename: str = "") -> str:
    if original_filename:
        _, ext = os.path.splitext(os.path.basename(original_filename))
        ext = ext.lower().strip()
        if re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
            return ext
    base_mime = str(mime_type or "").split(";")[0].strip().lower()
    if base_mime in WA_MIME_TO_EXT:
        return WA_MIME_TO_EXT[base_mime]
    mtype = str(media_type or "").strip().lower()
    if mtype in ("audio", "voice"):
        return ".ogg"
    if mtype == "image":
        return ".jpg"
    if mtype == "sticker":
        return ".webp"
    if mtype == "video":
        return ".mp4"
    return ".bin"

def download_whatsapp_media(
    media_id: str,
    media_type: str = "audio",
    mime_type: str = "",
    original_filename: str = "",
) -> Dict[str, Any]:
    """Fetch temporary download URL from Meta Graph API v25.0 and save file into static/uploads/."""
    clean_id = str(media_id or "").strip()
    if not clean_id:
        return {"success": False, "error": "Пустой media_id"}

    settings = get_settings()
    token = (settings.get("whatsapp_access_token") or "").strip()
    if not token or token == "EAAGdummyTokenTest":
        return {"success": False, "error": "Нет Permanent Access Token для скачивания медиа"}

    meta_url = f"https://graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}/{clean_id}"
    headers = {"Authorization": "Bearer " + token}
    try:
        with httpx.Client(timeout=30.0, follow_redirects=True) as http_client:
            info_resp = http_client.get(meta_url, headers=headers)
            if info_resp.status_code != 200:
                return {"success": False, "error": f"Meta media lookup HTTP {info_resp.status_code}: {info_resp.text[:300]}"}
            info_json = _parse_json_safe(info_resp)
            file_url = str((info_json or {}).get("url") or "").strip() if isinstance(info_json, dict) else ""
            resolved_mime = str((info_json or {}).get("mime_type") or mime_type or "").strip() if isinstance(info_json, dict) else str(mime_type or "")
            if not file_url:
                return {"success": False, "error": "Meta не вернула url для media_id"}

            bin_resp = http_client.get(file_url, headers=headers)
            if bin_resp.status_code != 200 or not bin_resp.content:
                return {"success": False, "error": f"Meta media download HTTP {bin_resp.status_code}"}
            content = bin_resp.content
            if len(content) > 25 * 1024 * 1024:
                return {"success": False, "error": "Файл превышает лимит 25 МБ"}

        uploads_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "uploads")
        os.makedirs(uploads_dir, exist_ok=True)

        ext = _resolve_wa_media_ext(media_type, resolved_mime, original_filename)
        safe_type = re.sub(r"[^a-z0-9_]", "", str(media_type or "media").lower()) or "media"
        safe_id_tail = re.sub(r"[^a-zA-Z0-9_-]", "", clean_id)[-12:] or "file"
        stored_fname = f"wa_{safe_type}_{int(time.time())}_{safe_id_tail}{ext}"
        save_path = os.path.join(uploads_dir, stored_fname)
        with open(save_path, "wb") as f:
            f.write(content)

        return {
            "success": True,
            "media_id": clean_id,
            "media_url": f"/static/uploads/{stored_fname}",
            "stored_filename": stored_fname,
            "filename": str(original_filename or stored_fname),
            "mime_type": resolved_mime,
            "size": len(content),
        }
    except Exception as e:
        return {"success": False, "error": str(e)}

def _append_message_to_chat_store(
    store: Dict[str, Any],
    phone: str,
    direction: str,
    text: str,
    msg_type: str = "text",
    wamid: str = "",
    timestamp_str: Optional[str] = None,
    ts_epoch: Optional[int] = None,
    status: str = "received",
    profile_name: str = "",
    sender_name: str = "",
    template_name: Optional[str] = None,
    template_language: Optional[str] = None,
    detail: str = "",
    increment_unread: bool = False,
    media_url: str = "",
    media_id: str = "",
    media_mime: str = "",
    media_filename: str = "",
    media_caption: str = "",
) -> Dict[str, Any]:
    clean_phone = normalize_whatsapp_phone(phone)
    if not clean_phone:
        return {}
    now_epoch = int(ts_epoch if ts_epoch is not None else time.time())
    ts_str = timestamp_str or datetime.fromtimestamp(now_epoch).strftime("%Y-%m-%d %H:%M:%S")

    chat = store.get(clean_phone)
    if not isinstance(chat, dict):
        chat = {
            "phone": clean_phone,
            "profile_name": "",
            "unread_count": 0,
            "last_message": "",
            "last_message_at": ts_str,
            "last_message_ts": now_epoch,
            "last_incoming_at": "",
            "last_incoming_ts": 0,
            "messages": [],
        }
        store[clean_phone] = chat

    if profile_name and str(profile_name).strip():
        chat["profile_name"] = str(profile_name).strip()

    msgs = chat.get("messages")
    if not isinstance(msgs, list):
        msgs = []
        chat["messages"] = msgs

    # Deduplicate by wamid if present
    clean_wamid = str(wamid or "").strip()
    if clean_wamid:
        for existing in msgs:
            if isinstance(existing, dict) and str(existing.get("id") or "").strip() == clean_wamid:
                if media_url and not existing.get("media_url"):
                    existing["media_url"] = media_url
                    existing["media_id"] = media_id
                    existing["media_mime"] = media_mime
                    existing["media_filename"] = media_filename
                    existing["media_caption"] = media_caption
                return existing

    entry = {
        "id": clean_wamid or f"local_{now_epoch}_{len(msgs)}",
        "direction": direction,
        "type": msg_type or "text",
        "text": str(text or ""),
        "template": template_name,
        "template_language": template_language,
        "status": status,
        "timestamp": ts_str,
        "ts": now_epoch,
        "sender_name": str(sender_name or ""),
        "detail": str(detail or ""),
        "media_url": str(media_url or ""),
        "media_id": str(media_id or ""),
        "media_mime": str(media_mime or ""),
        "media_filename": str(media_filename or ""),
        "media_caption": str(media_caption or ""),
    }
    msgs.append(entry)
    if len(msgs) > 100:
        chat["messages"] = msgs[-100:]

    chat["last_message"] = entry["text"][:200]
    if now_epoch >= int(chat.get("last_message_ts") or 0):
        chat["last_message_at"] = ts_str
        chat["last_message_ts"] = now_epoch

    if direction == "in":
        if now_epoch >= int(chat.get("last_incoming_ts") or 0):
            chat["last_incoming_at"] = ts_str
            chat["last_incoming_ts"] = now_epoch
        if increment_unread:
            chat["unread_count"] = int(chat.get("unread_count") or 0) + 1

    return entry

def _build_client_phone_lookup() -> Dict[str, Dict[str, Any]]:
    """Build exact and last-8-digit phone lookup across CRM clients and their additional contacts."""
    lookup: Dict[str, Dict[str, Any]] = {}
    try:
        clients = list_clients()
    except Exception:
        clients = []
    for c in clients:
        if not isinstance(c, dict):
            continue
        phones_to_index = []
        if c.get("phone"):
            phones_to_index.append(c.get("phone"))
        if c.get("secondary_contact_phone"):
            phones_to_index.append(c.get("secondary_contact_phone"))
        extra = c.get("additional_contacts")
        if isinstance(extra, list):
            for ac in extra:
                if isinstance(ac, dict) and ac.get("phone"):
                    phones_to_index.append(ac.get("phone"))
        for raw_p in phones_to_index:
            norm = normalize_whatsapp_phone(raw_p)
            if not norm:
                continue
            lookup.setdefault(norm, c)
            if len(norm) >= 8:
                lookup.setdefault(norm[-8:], c)
    return lookup

def _match_client_by_phone(phone: str, lookup: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    norm = normalize_whatsapp_phone(phone)
    if not norm:
        return None
    if norm in lookup:
        return lookup[norm]
    if len(norm) >= 8 and norm[-8:] in lookup:
        return lookup[norm[-8:]]
    return None

def list_whatsapp_chats(search: str = "") -> List[Dict[str, Any]]:
    store = get_whatsapp_chats_store()
    client_lookup = _build_client_phone_lookup()
    now_ts = int(time.time())
    q = str(search or "").strip().lower()
    q_digits = normalize_whatsapp_phone(q) if q else ""

    result: List[Dict[str, Any]] = []
    for phone, chat in store.items():
        if not isinstance(chat, dict):
            continue
        clean_phone = normalize_whatsapp_phone(phone)
        if not clean_phone:
            continue
        matched_client = _match_client_by_phone(clean_phone, client_lookup)
        client_id = matched_client.get("id") if matched_client else None
        client_name = str(matched_client.get("name") or "").strip() if matched_client else ""
        company = str(matched_client.get("company") or "").strip() if matched_client else ""
        profile_name = str(chat.get("profile_name") or "").strip()
        display_name = client_name or profile_name or f"+{clean_phone}"

        last_in_ts = int(chat.get("last_incoming_ts") or 0)
        elapsed_in = (now_ts - last_in_ts) if last_in_ts > 0 else 9999999
        within_24h = last_in_ts > 0 and elapsed_in <= 86400
        hours_left_24h = max(0, int((86400 - elapsed_in) // 3600)) if within_24h else 0

        if q:
            haystack = f"{display_name} {profile_name} {company} {clean_phone} {chat.get('last_message') or ''}".lower()
            if q not in haystack and not (q_digits and q_digits in clean_phone):
                continue

        msgs = chat.get("messages") if isinstance(chat.get("messages"), list) else []
        result.append({
            "phone": clean_phone,
            "display_name": display_name,
            "profile_name": profile_name,
            "client_id": client_id,
            "client_name": client_name,
            "company": company,
            "unread_count": int(chat.get("unread_count") or 0),
            "last_message": str(chat.get("last_message") or ""),
            "last_message_at": str(chat.get("last_message_at") or ""),
            "last_message_ts": int(chat.get("last_message_ts") or 0),
            "last_incoming_at": str(chat.get("last_incoming_at") or ""),
            "within_24h": within_24h,
            "hours_left_24h": hours_left_24h,
            "total_messages": len(msgs),
        })

    result.sort(key=lambda item: (item["last_message_ts"], item["unread_count"]), reverse=True)
    return result

def get_whatsapp_chat_messages(phone: str, mark_read: bool = True) -> Dict[str, Any]:
    clean_phone = normalize_whatsapp_phone(phone)
    store = get_whatsapp_chats_store()
    chat = store.get(clean_phone)
    if mark_read and isinstance(chat, dict) and int(chat.get("unread_count") or 0) > 0:
        chat["unread_count"] = 0
        save_whatsapp_chats_store(store)

    client_lookup = _build_client_phone_lookup()
    matched_client = _match_client_by_phone(clean_phone, client_lookup)
    client_id = matched_client.get("id") if matched_client else None
    client_name = str(matched_client.get("name") or "").strip() if matched_client else ""
    company = str(matched_client.get("company") or "").strip() if matched_client else ""
    profile_name = str((chat or {}).get("profile_name") or "").strip()
    display_name = client_name or profile_name or (f"+{clean_phone}" if clean_phone else "")

    now_ts = int(time.time())
    last_in_ts = int((chat or {}).get("last_incoming_ts") or 0)
    elapsed_in = (now_ts - last_in_ts) if last_in_ts > 0 else 9999999
    within_24h = last_in_ts > 0 and elapsed_in <= 86400
    hours_left_24h = max(0, int((86400 - elapsed_in) // 3600)) if within_24h else 0

    msgs = (chat or {}).get("messages") if isinstance((chat or {}).get("messages"), list) else []
    return {
        "phone": clean_phone,
        "display_name": display_name,
        "profile_name": profile_name,
        "client_id": client_id,
        "client_name": client_name,
        "company": company,
        "within_24h": within_24h,
        "hours_left_24h": hours_left_24h,
        "last_incoming_at": str((chat or {}).get("last_incoming_at") or ""),
        "unread_count": int((chat or {}).get("unread_count") or 0),
        "messages": msgs,
    }

def reply_whatsapp_chat(
    phone: str,
    message_text: str = "",
    sender_name: str = "",
    message_type: str = "text",
    template_name: Optional[str] = None,
    template_language: str = "ru",
    template_params: Optional[List[str]] = None,
    header_image_url: Optional[str] = None,
) -> Dict[str, Any]:
    clean_phone = normalize_whatsapp_phone(phone)
    if not clean_phone or len(clean_phone) < 7:
        return {"success": False, "error": "Некорректный номер телефона получателя"}

    eff_type = str(message_type or "text").strip().lower()
    if eff_type not in ("text", "template"):
        eff_type = "template" if (template_name or "").strip() else "text"

    send_res = send_whatsapp_message(
        to_phone=clean_phone,
        message_text=message_text,
        template_name=template_name if eff_type == "template" else None,
        template_language=template_language or "ru",
        template_params=template_params if eff_type == "template" else None,
        message_type=eff_type,
        header_image_url=header_image_url if eff_type == "template" else None,
    )

    log_entry = send_res.get("log") if isinstance(send_res.get("log"), dict) else {}
    msg_text = str(log_entry.get("text") or message_text or "").strip()
    store = get_whatsapp_chats_store()
    chat_msg = _append_message_to_chat_store(
        store,
        phone=clean_phone,
        direction="out",
        text=msg_text,
        msg_type=eff_type,
        wamid=str(send_res.get("wamid") or log_entry.get("wamid") or ""),
        timestamp_str=log_entry.get("sent_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ts_epoch=int(time.time()),
        status=str(send_res.get("status") or log_entry.get("status") or ("accepted" if send_res.get("success") else "failed")),
        sender_name=sender_name,
        template_name=template_name if eff_type == "template" else None,
        template_language=template_language if eff_type == "template" else None,
        detail=str(log_entry.get("detail") or send_res.get("error") or ""),
        increment_unread=False,
    )
    if clean_phone in store:
        store[clean_phone]["unread_count"] = 0
    save_whatsapp_chats_store(store)
    return {
        **send_res,
        "chat_message": chat_msg,
        "phone": clean_phone,
    }

def _format_meta_webhook_errors(errors: Any) -> tuple:
    if not isinstance(errors, list) or not errors:
        return None, ""
    first = errors[0] if isinstance(errors[0], dict) else {}
    code = first.get("code")
    parts = []
    for err in errors:
        if not isinstance(err, dict):
            continue
        c = err.get("code")
        title = err.get("title") or err.get("message") or ""
        ed = err.get("error_data") if isinstance(err.get("error_data"), dict) else {}
        details = ed.get("details") or ""
        chunk = f"[{c}] " if c is not None else ""
        if title and details and details not in title:
            chunk += f"{title}: {details}"
        else:
            chunk += str(title or details or json.dumps(err, ensure_ascii=False))
        if chunk.strip():
            parts.append(chunk.strip())
    return code, "; ".join(parts)

def process_whatsapp_webhook(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Process Meta WhatsApp Cloud API webhook events (statuses and incoming messages)."""
    if not isinstance(payload, dict):
        return {"updated_statuses": 0, "received_messages": 0}

    logs = get_whatsapp_logs()
    chats_store = get_whatsapp_chats_store()
    logs_modified = False
    chats_modified = False
    updated_statuses = 0
    received_messages = 0
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now_ts = int(time.time())

    # Map wamid -> index in logs for fast lookup
    wamid_index: Dict[str, int] = {}
    for idx, item in enumerate(logs):
        if isinstance(item, dict):
            wid = str(item.get("wamid") or "").strip()
            if wid and wid not in wamid_index:
                wamid_index[wid] = idx

    status_rank = {"pending": 0, "accepted": 1, "sent": 2, "delivered": 3, "read": 4, "failed": 5}

    entries = payload.get("entry") or []
    if not isinstance(entries, list):
        entries = []

    incoming_records: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes") or []
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue

            # Map wa_id -> WhatsApp profile name from contacts[]
            contact_profiles: Dict[str, str] = {}
            contacts = value.get("contacts") or []
            if isinstance(contacts, list):
                for ct in contacts:
                    if not isinstance(ct, dict):
                        continue
                    c_wa_id = normalize_whatsapp_phone(ct.get("wa_id") or "")
                    prof = ct.get("profile") if isinstance(ct.get("profile"), dict) else {}
                    p_name = str(prof.get("name") or "").strip()
                    if c_wa_id and p_name:
                        contact_profiles[c_wa_id] = p_name

            # 1. Delivery status updates: sent, delivered, read, failed
            statuses = value.get("statuses") or []
            if isinstance(statuses, list):
                for st in statuses:
                    if not isinstance(st, dict):
                        continue
                    wamid = str(st.get("id") or "").strip()
                    new_status = str(st.get("status") or "").strip().lower()
                    recipient_id = normalize_whatsapp_phone(st.get("recipient_id") or "")
                    if not new_status:
                        continue

                    err_code, err_text = _format_meta_webhook_errors(st.get("errors"))
                    status_ts = st.get("timestamp")
                    ts_str = now_str
                    if status_ts:
                        try:
                            ts_str = datetime.fromtimestamp(int(status_ts)).strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            ts_str = now_str

                    detail_text = f"Webhook ({ts_str}): {new_status}"
                    if err_text:
                        detail_text = f"Meta Error {err_text}"

                    idx = wamid_index.get(wamid) if wamid else None
                    if idx is not None:
                        existing = logs[idx]
                        cur_status = str(existing.get("status") or "").lower()
                        # Always allow failed or forward progression (accepted -> sent -> delivered -> read)
                        if new_status == "failed" or status_rank.get(new_status, 0) >= status_rank.get(cur_status, 0):
                            existing["status"] = new_status
                        existing["updated_at"] = ts_str
                        if recipient_id and not existing.get("wa_id"):
                            existing["wa_id"] = recipient_id
                        if err_code is not None:
                            existing["error_code"] = err_code
                        existing["detail"] = detail_text
                        logs_modified = True
                        updated_statuses += 1
                    elif wamid:
                        # Record status webhook even if message wasn't in local log (e.g., sent externally or older than 250 entries)
                        new_entry = {
                            "phone": recipient_id,
                            "clean_phone": recipient_id,
                            "text": "[Webhook статус Meta]",
                            "message_type": "webhook",
                            "template": None,
                            "template_language": None,
                            "template_params": [],
                            "wamid": wamid,
                            "wa_id": recipient_id,
                            "sent_at": ts_str,
                            "updated_at": ts_str,
                            "status": new_status,
                            "error_code": err_code,
                            "detail": detail_text,
                        }
                        logs.insert(0, new_entry)
                        logs = logs[:250]
                        # Rebuild index map after insert
                        wamid_index = {
                            str(item.get("wamid") or "").strip(): i
                            for i, item in enumerate(logs)
                            if isinstance(item, dict) and str(item.get("wamid") or "").strip()
                        }
                        logs_modified = True
                        updated_statuses += 1

                    # Also update outgoing message status inside WhatsApp chat threads
                    if wamid:
                        target_chats = [chats_store[recipient_id]] if (recipient_id and recipient_id in chats_store) else list(chats_store.values())
                        for ch in target_chats:
                            if not isinstance(ch, dict):
                                continue
                            for cm in (ch.get("messages") or []):
                                if isinstance(cm, dict) and str(cm.get("id") or "").strip() == wamid:
                                    cur_st = str(cm.get("status") or "").lower()
                                    if new_status == "failed" or status_rank.get(new_status, 0) >= status_rank.get(cur_st, 0):
                                        cm["status"] = new_status
                                    cm["detail"] = detail_text
                                    chats_modified = True

            # 2. Incoming client messages (opens 24-hour conversation window)
            messages = value.get("messages") or []
            if isinstance(messages, list):
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    from_phone = normalize_whatsapp_phone(msg.get("from") or "")
                    if not from_phone:
                        continue
                    msg_id = str(msg.get("id") or "").strip()
                    msg_type = str(msg.get("type") or "unknown").strip().lower()
                    msg_body = _extract_whatsapp_incoming_text(msg)
                    msg_ts_raw = msg.get("timestamp")
                    msg_ts_epoch = now_ts
                    msg_ts_str = now_str
                    if msg_ts_raw:
                        try:
                            msg_ts_epoch = int(msg_ts_raw)
                            msg_ts_str = datetime.fromtimestamp(msg_ts_epoch).strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            msg_ts_epoch = now_ts
                            msg_ts_str = now_str

                    # Download incoming media (audio/voice, image, document, video, sticker) via Graph API v25.0
                    media_url = ""
                    media_id = ""
                    media_mime = ""
                    media_filename = ""
                    media_caption = ""
                    media_detail = ""
                    if msg_type in ("audio", "voice", "image", "document", "video", "sticker"):
                        media_obj = msg.get(msg_type)
                        if not isinstance(media_obj, dict) and msg_type == "voice":
                            media_obj = msg.get("audio")
                        if isinstance(media_obj, dict):
                            media_id = str(media_obj.get("id") or "").strip()
                            media_mime = str(media_obj.get("mime_type") or "").strip()
                            media_filename = str(media_obj.get("filename") or "").strip()
                            media_caption = str(media_obj.get("caption") or "").strip()
                            already_has_media = False
                            if msg_id and from_phone in chats_store and isinstance(chats_store[from_phone], dict):
                                for ex_m in (chats_store[from_phone].get("messages") or []):
                                    if isinstance(ex_m, dict) and str(ex_m.get("id") or "").strip() == msg_id and ex_m.get("media_url"):
                                        already_has_media = True
                                        media_url = str(ex_m.get("media_url") or "")
                                        break
                            if media_id and not already_has_media:
                                dl = download_whatsapp_media(
                                    media_id=media_id,
                                    media_type=msg_type,
                                    mime_type=media_mime,
                                    original_filename=media_filename,
                                )
                                if dl.get("success"):
                                    media_url = str(dl.get("media_url") or "")
                                    media_mime = str(dl.get("mime_type") or media_mime)
                                    media_filename = str(dl.get("filename") or media_filename)
                                else:
                                    media_detail = str(dl.get("error") or "")

                    p_name = contact_profiles.get(from_phone, "")
                    _append_message_to_chat_store(
                        chats_store,
                        phone=from_phone,
                        direction="in",
                        text=msg_body,
                        msg_type=msg_type,
                        wamid=msg_id,
                        timestamp_str=msg_ts_str,
                        ts_epoch=msg_ts_epoch,
                        status="received",
                        profile_name=p_name,
                        detail=media_detail,
                        increment_unread=True,
                        media_url=media_url,
                        media_id=media_id,
                        media_mime=media_mime,
                        media_filename=media_filename,
                        media_caption=media_caption,
                    )
                    chats_modified = True

                    incoming_records.append({
                        "wamid": msg_id,
                        "from": from_phone,
                        "profile_name": p_name,
                        "type": msg_type,
                        "body": msg_body,
                        "media_id": media_id,
                        "media_url": media_url,
                        "media_mime": media_mime,
                        "media_filename": media_filename,
                        "received_at": msg_ts_str,
                    })
                    received_messages += 1

    if logs_modified:
        save_setting("whatsapp_logs_json", json.dumps(logs[:250], ensure_ascii=False))

    if chats_modified:
        save_whatsapp_chats_store(chats_store)

    if incoming_records:
        try:
            settings = get_settings()
            raw_in = settings.get("whatsapp_incoming_json") or "[]"
            existing_in = json.loads(raw_in) if isinstance(raw_in, str) else raw_in
            if not isinstance(existing_in, list):
                existing_in = []
            for rec in incoming_records:
                existing_in.insert(0, rec)
            save_setting("whatsapp_incoming_json", json.dumps(existing_in[:100], ensure_ascii=False))
        except Exception:
            pass

    return {"updated_statuses": updated_statuses, "received_messages": received_messages}

# ==================== SALES OVERDUE REMINDERS (>90 DAYS BEFORE "В банке") ====================

SALES_PRE_BANK_STAGES = ("new", "selection", "estimate")
SALES_STAGE_LABELS = {
    "new": "Новая сделка",
    "selection": "Подбор спецтехники",
    "estimate": "Коммерческое предложение",
    "in_bank": "В банке",
    "approved": "Одобрено",
    "contract": "Контракт",
    "manufacturer_order": "Заказ у производителя",
    "shipment": "Отгрузка",
    "pre_sale": "Предпродажка",
    "handover": "Сдача",
    "completed": "Завершить сделку",
}

_sales_reminder_sync_ts: float = 0.0
_sales_reminder_cached_alerts: List[Dict[str, Any]] = []
_SALES_REMINDER_SYNC_TTL = 20.0

def _parse_deal_created_datetime(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val.replace(tzinfo=None) if val.tzinfo else val
    s = str(val).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s[:len(fmt) + 2].strip(), fmt)
        except Exception:
            pass
    try:
        iso_clean = s.replace("Z", "").split("+")[0].split(".")[0]
        return datetime.fromisoformat(iso_clean)
    except Exception:
        return None

def _split_responsible_names(raw_resp: Optional[str]) -> List[str]:
    if not raw_resp:
        return []
    out = []
    for part in re.split(r"[,;\n]+", str(raw_resp)):
        clean = part.strip()
        if clean and clean.lower() not in ("не назначен", "—", "-"):
            out.append(clean)
    return out

def _matches_user_responsible(user_obj: Optional[Dict[str, Any]], responsible_list: List[str]) -> bool:
    if not user_obj or not responsible_list:
        return False
    u_full = str(user_obj.get("full_name") or "").strip().lower()
    u_base = u_full.split("(")[0].strip() if u_full else ""
    u_uname = str(user_obj.get("username") or "").strip().lower()
    candidates = {c for c in (u_full, u_base, u_uname) if c}
    if not candidates:
        return False
    for r in responsible_list:
        r_low = str(r or "").strip().lower()
        r_base = r_low.split("(")[0].strip() if r_low else ""
        if r_low in candidates or (r_base and r_base in candidates):
            return True
    return False

def sync_sales_overdue_reminders(force: bool = False) -> List[Dict[str, Any]]:
    """
    Scans Sales Dept deals that have been open for > 90 days without reaching stage 'in_bank' ('В банке').
    Ensures urgent reminder tasks exist for both the responsible employee(s) and Administrator 'admin'
    (with the exact deal title), and optionally sends live WhatsApp alerts if configured.
    """
    global _sales_reminder_sync_ts, _sales_reminder_cached_alerts
    now_ts = time.time()
    if (not force) and _sales_reminder_sync_ts > 0 and ((now_ts - _sales_reminder_sync_ts) < _SALES_REMINDER_SYNC_TTL):
        return list(_sales_reminder_cached_alerts)
    if not DATABASE_READY:
        return []

    now_dt = datetime.now()
    alerts: List[Dict[str, Any]] = []

    with get_database_client() as client:
        dl_r = client.get("/deals", params={"select": "*,clients(name,company)", "order": "id.desc"})
        raw_deals = dl_r.json() if dl_r.status_code == 200 else []

        us_r = client.get("/users", params={"select": "id,username,full_name,role,phone", "order": "id.asc"})
        all_users = us_r.json() if us_r.status_code == 200 else []

        tsk_r = client.get("/tasks", params={"select": "id,deal_id,notes,status"})
        existing_tasks = tsk_r.json() if tsk_r.status_code == 200 else []

        st_r = client.get("/settings", params={"select": "key,value"})
        settings_map = {str(it.get("key") or ""): str(it.get("value") or "") for it in (st_r.json() if st_r.status_code == 200 else [])}

        # Resolve Administrator "admin"
        admin_user = next((u for u in all_users if str(u.get("username") or "").strip().lower() == "admin"), None)
        if not admin_user:
            admin_user = next((u for u in all_users if str(u.get("role") or "").strip().lower() == "admin"), None)
        admin_display = (admin_user.get("full_name") or "admin").strip() if admin_user else "admin"

        # Existing task deduplication tags: (deal_id, target_key)
        existing_reminder_keys = set()
        for t in existing_tasks:
            t_notes = str(t.get("notes") or "")
            m_d = re.search(r"\[SALES_90D_OVERDUE_DEAL:(\d+)\]", t_notes)
            m_t = re.search(r"\[TARGET:([^\]]+)\]", t_notes)
            if m_d and m_t:
                existing_reminder_keys.add((int(m_d.group(1)), m_t.group(1).strip().lower()))

        wa_phone_id = settings_map.get("whatsapp_phone_number_id", "").strip()
        wa_token = settings_map.get("whatsapp_access_token", "").strip()
        wa_live_ready = bool(wa_phone_id and wa_token and wa_token != "EAAGdummyTokenTest" and wa_phone_id != "1234567890")

        for d in raw_deals:
            raw_desc = d.get("description") or ""
            _, dtype, _, outcome = parse_deal_description(raw_desc, d.get("title") or "")
            if dtype != "sales":
                continue
            stage = str(d.get("stage") or "").strip().lower()
            if outcome == "failed" or stage == "cancelled" or stage not in SALES_PRE_BANK_STAGES:
                continue

            created_dt = _parse_deal_created_datetime(d.get("created_at"))
            if not created_dt:
                continue
            age_days = (now_dt - created_dt).total_seconds() / 86400.0
            if age_days <= 90.0:
                continue

            deal_id = int(d["id"])
            deal_title = str(d.get("title") or f"Сделка #{deal_id}").strip()
            days_int = int(age_days)
            stage_label = SALES_STAGE_LABELS.get(stage, stage)
            resp_raw = str(d.get("responsible") or "").strip()
            resp_list = _split_responsible_names(resp_raw)
            cl = d.get("clients") or {}
            client_name = str(cl.get("name") or cl.get("company") or "").strip()

            alert_msg = (
                f"Просрочка сроков (> 90 дн.): сделка «{deal_title}» (#{deal_id}) уже {days_int} дн. "
                f"находится на стадии «{stage_label}» и не дошла до стадии «В банке»."
            )
            alerts.append({
                "deal_id": deal_id,
                "deal_title": deal_title,
                "stage": stage,
                "stage_label": stage_label,
                "days_overdue": days_int,
                "responsible": resp_raw or "Не назначен",
                "responsible_list": resp_list,
                "client_name": client_name,
                "created_at": str(d.get("created_at") or ""),
                "message": alert_msg,
            })

            # Build deduplicated targets: responsible employee(s) + Administrator "admin"
            targets: List[tuple[str, str, Optional[Dict[str, Any]]]] = []
            seen_target_keys = set()
            for r_name in resp_list:
                matched_u = next((u for u in all_users if _matches_user_responsible(u, [r_name])), None)
                t_key = (matched_u.get("username") or r_name).strip().lower() if matched_u else r_name.lower()
                if t_key == "admin":
                    # Admin will be added explicitly below under target_key='admin'
                    continue
                if t_key not in seen_target_keys:
                    seen_target_keys.add(t_key)
                    targets.append((t_key, r_name, matched_u))

            # Always include Administrator "admin"
            if "admin" not in seen_target_keys:
                seen_target_keys.add("admin")
                targets.append(("admin", f"{admin_display} (admin)" if admin_display.lower() != "admin" else "admin", admin_user))

            for t_key, t_display, t_user in targets:
                if (deal_id, t_key) not in existing_reminder_keys:
                    try:
                        task_notes = (
                            f"{alert_msg} Ответственный: {resp_raw or 'Не назначен'}. "
                            f"[SALES_90D_OVERDUE_DEAL:{deal_id}][TARGET:{t_key}]"
                        )
                        create_task({
                            "title": f"⚠️ Просрочка > 90 дн. (не в банке): {deal_title}",
                            "deal_id": deal_id,
                            "client_id": d.get("client_id"),
                            "due_date": now_dt.strftime("%Y-%m-%d %H:%M"),
                            "priority": "urgent",
                            "status": "pending",
                            "remind": 1,
                            "responsible": t_display,
                            "notes": task_notes,
                        })
                        existing_reminder_keys.add((deal_id, t_key))
                    except Exception:
                        pass

                # Optional live WhatsApp notification if Cloud API is configured and user has a phone
                if wa_live_ready and t_user and str(t_user.get("phone") or "").strip():
                    wa_flag_key = f"sales_90d_wa_sent_{deal_id}_{t_key}"
                    if settings_map.get(wa_flag_key) != "1":
                        try:
                            wa_res = send_whatsapp_message(str(t_user.get("phone")).strip(), alert_msg)
                            if wa_res.get("success") and not wa_res.get("simulated"):
                                save_setting(wa_flag_key, "1")
                                settings_map[wa_flag_key] = "1"
                        except Exception:
                            pass

    _sales_reminder_cached_alerts = list(alerts)
    _sales_reminder_sync_ts = now_ts
    return alerts

def get_user_sales_overdue_reminders(
    user_id: Optional[int],
    username: Optional[str] = None,
    role: Optional[str] = None,
    force_sync: bool = False,
) -> Dict[str, Any]:
    alerts = sync_sales_overdue_reminders(force=force_sync)
    user_obj = get_user_by_id(int(user_id)) if (user_id and int(user_id) > 0) else None
    eff_username = str((user_obj.get("username") if user_obj else username) or "").strip().lower()
    eff_role = str((user_obj.get("role") if user_obj else role) or "").strip().lower()
    is_admin_recipient = (eff_username == "admin" or eff_role == "admin")

    dismissed_ids = set()
    if user_id and int(user_id) > 0 and DATABASE_READY:
        try:
            with get_database_client() as client:
                r = client.get("/settings", params={"key": f"eq.dismissed_sales_reminders_{int(user_id)}"})
                if r.status_code == 200 and r.json():
                    parsed = json.loads(r.json()[0].get("value") or "[]")
                    if isinstance(parsed, list):
                        dismissed_ids = {int(x) for x in parsed if str(x).isdigit()}
        except Exception:
            pass

    my_items: List[Dict[str, Any]] = []
    for a in alerts:
        if is_admin_recipient or _matches_user_responsible(user_obj, a.get("responsible_list") or []):
            item = dict(a)
            item["is_read"] = int(a["deal_id"]) in dismissed_ids
            my_items.append(item)

    unread_count = sum(1 for it in my_items if not it["is_read"])
    return {
        "items": my_items,
        "unread_count": unread_count,
        "total_count": len(my_items),
    }

def dismiss_user_sales_reminder(user_id: int, deal_id: Optional[int] = None) -> Dict[str, Any]:
    uid = int(user_id)
    dismissed_ids = set()
    if DATABASE_READY:
        try:
            with get_database_client() as client:
                r = client.get("/settings", params={"key": f"eq.dismissed_sales_reminders_{uid}"})
                if r.status_code == 200 and r.json():
                    parsed = json.loads(r.json()[0].get("value") or "[]")
                    if isinstance(parsed, list):
                        dismissed_ids = {int(x) for x in parsed if str(x).isdigit()}
        except Exception:
            pass

    if deal_id is not None and int(deal_id) > 0:
        dismissed_ids.add(int(deal_id))
    else:
        for a in sync_sales_overdue_reminders(force=False):
            dismissed_ids.add(int(a["deal_id"]))

    save_setting(f"dismissed_sales_reminders_{uid}", json.dumps(sorted(dismissed_ids)))
    return {"dismissed": sorted(dismissed_ids), "message": "Напоминание отмечено как прочитанное"}