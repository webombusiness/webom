import json
import os
import io
import sqlite3
import secrets
import string
import re
import socket
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import parse_qs, unquote, urlparse

from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageChops

import qrcode
from dotenv import load_dotenv
from flask import (
    Flask, render_template, request, redirect, url_for,
    session, send_file, abort, flash
)
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "database.db"

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")

if not app.secret_key:
    raise RuntimeError("SECRET_KEY .env file mein set karo.")

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH")

if not ADMIN_PASSWORD_HASH:
    raise RuntimeError("ADMIN_PASSWORD_HASH .env file mein set karo.")

GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()

# WebOM company contact configuration.
# BOTH company numbers are controlled only through .env.
# Number 1 is the primary/order number. Number 2 is the backup number.
# If Number 1 is missing/invalid, Number 2 is used for orders and extensions.
def normalize_phone_number(value):
    if not isinstance(value, str):
        return ""
    digits = re.sub(r"\D", "", value)
    if not 8 <= len(digits) <= 15:
        return ""
    return digits

def get_company_whatsapp_numbers():
    number_1 = normalize_phone_number(os.getenv("WHATSAPP_NUMBER_1", ""))
    number_2 = normalize_phone_number(os.getenv("WHATSAPP_NUMBER_2", ""))
    return number_1, number_2

def get_company_whatsapp_order_number():
    number_1, number_2 = get_company_whatsapp_numbers()
    return number_1 or number_2


def get_db():
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    return connection


def next_client_code():
    connection = get_db()
    rows = connection.execute(
        "SELECT client_code FROM clients WHERE client_code IS NOT NULL AND client_code != ''"
    ).fetchall()
    connection.close()

    highest = 0
    for row in rows:
        code = (row["client_code"] or "").strip().upper()
        match = re.fullmatch(r"WEB-(\d+)", code)
        if match:
            highest = max(highest, int(match.group(1)))

    return f"WEB-{highest + 1:04d}"


def make_company_slug(company_name, client_code):
    base_slug = re.sub(r"[^a-z0-9]+", "-", company_name.lower()).strip("-")
    if not base_slug:
        base_slug = "business"
    return f"{base_slug}-{client_code.lower()}"


def now_utc():
    return datetime.now(timezone.utc)


def normalize_login_identifier(value):
    """Normalize an email/mobile identifier used for client login."""
    value = (value or "").strip()
    if "@" in value:
        return value.lower()
    digits = re.sub(r"\D", "", value)
    if digits.startswith("0") and len(digits) == 11:
        digits = "91" + digits[1:]
    elif len(digits) == 10:
        digits = "91" + digits
    return digits


def normalized_phone_for_login(value):
    """Return a canonical digit-only phone representation for comparisons."""
    value = (value or "").strip()
    digits = re.sub(r"\D", "", value)
    if digits.startswith("0") and len(digits) == 11:
        digits = "91" + digits[1:]
    elif len(digits) == 10:
        digits = "91" + digits
    return digits


# WebOM reporting day/month follows India Standard Time (IST).
REPORTING_TZ = timezone(timedelta(hours=5, minutes=30))


def now_ist():
    return datetime.now(REPORTING_TZ)


def parse_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_plan_expired(client):
    expiry = parse_date(client["valid_until"])
    return expiry is not None and now_utc() >= expiry


def sync_expired_payments():
    connection = get_db()
    current_time = now_utc().isoformat()
    connection.execute(
        """
        UPDATE clients
        SET payment_status = 'Pending'
        WHERE valid_until IS NOT NULL
          AND valid_until <= ?
          AND payment_status = 'Paid'
        """,
        (current_time,),
    )
    connection.commit()
    connection.close()


def log_client_activity(client_id, action, details=""):
    connection = get_db()
    connection.execute(
        "INSERT INTO client_activity (client_id, action, details) VALUES (?, ?, ?)",
        (client_id, action, details),
    )
    connection.commit()
    connection.close()


def client_status(client):
    if not client["is_active"]:
        return "Inactive"
    if is_plan_expired(client):
        return "Inactive"
    return "Active"


def days_left(client):
    expiry = parse_date(client["valid_until"])
    if expiry is None:
        return 0
    seconds_left = (expiry - now_utc()).total_seconds()
    if seconds_left <= 0:
        return 0
    # Remaining days ko hamesha upar round karo: 30, 29, 28...
    return int((seconds_left + 86399) // 86400)



# =========================
# AI API ROTATION + FALLBACK
# =========================

# Maximum time allowed for one AI provider request.
# If the primary API does not respond within this time, the next assigned
# API is tried automatically.
AI_PROVIDER_TIMEOUT = int(os.getenv("AI_PROVIDER_TIMEOUT", "30"))


# Add another provider here later if you want to expand the pool.
# Only providers with a key present in .env are activated.
API_POOL_CONFIG = [
    {
        "name": "Groq #1",
        "provider": "groq",
        "api_key_env": "GROQ_API_KEY",
        "model_env": "GROQ_MODEL",
        "default_model": "openai/gpt-oss-20b",
    },
    {
        "name": "Gemini #1",
        "provider": "gemini",
        "api_key_env": "GEMINI_API_KEY",
        "model_env": "GEMINI_MODEL",
        "default_model": "gemini-3.6-flash",
    },
    {
        "name": "Cerebras #1",
        "provider": "cerebras",
        "api_key_env": "CEREBRAS_API_KEY",
        "model_env": "CEREBRAS_MODEL",
        "default_model": "gpt-oss-120b",
    },
]


def create_api_tables(connection):
    """
    Create/migrate the API tables without deleting existing client data.

    Older WebOM versions used:
      - api_key_env
      - no model_env/default_model
      - sometimes no assigned_order

    Newer code must be able to start safely with those existing databases.
    """
    connection.execute("""
        CREATE TABLE IF NOT EXISTS api_pools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            provider TEXT NOT NULL,
            api_key_env TEXT,
            model_env TEXT,
            default_model TEXT,
            priority INTEGER DEFAULT 100,
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Migrate an API table created by an earlier version.
    columns = {
        row["name"]
        for row in connection.execute(
            "PRAGMA table_info(api_pools)"
        ).fetchall()
    }

    if "api_key_env" not in columns:
        connection.execute(
            "ALTER TABLE api_pools ADD COLUMN api_key_env TEXT"
        )

    if "model_env" not in columns:
        connection.execute(
            "ALTER TABLE api_pools ADD COLUMN model_env TEXT"
        )

    if "default_model" not in columns:
        connection.execute(
            "ALTER TABLE api_pools ADD COLUMN default_model TEXT"
        )

    if "priority" not in columns:
        connection.execute(
            "ALTER TABLE api_pools ADD COLUMN priority INTEGER DEFAULT 100"
        )

    if "is_active" not in columns:
        connection.execute(
            "ALTER TABLE api_pools ADD COLUMN is_active INTEGER DEFAULT 1"
        )

    # A broken intermediate version used env_key. If that column exists,
    # copy it into the stable api_key_env column and keep working.
    columns = {
        row["name"]
        for row in connection.execute(
            "PRAGMA table_info(api_pools)"
        ).fetchall()
    }

    if "env_key" in columns:
        connection.execute("""
            UPDATE api_pools
            SET api_key_env = env_key
            WHERE (api_key_env IS NULL OR api_key_env = '')
              AND env_key IS NOT NULL
              AND env_key != ''
        """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS client_api_assignments (
            client_id INTEGER PRIMARY KEY,
            primary_pool_id INTEGER NOT NULL,
            backup_pool_id INTEGER,
            assigned_order INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE CASCADE,
            FOREIGN KEY (primary_pool_id) REFERENCES api_pools(id),
            FOREIGN KEY (backup_pool_id) REFERENCES api_pools(id)
        )
    """)

    assignment_columns = {
        row["name"]
        for row in connection.execute(
            "PRAGMA table_info(client_api_assignments)"
        ).fetchall()
    }

    if "assigned_order" not in assignment_columns:
        connection.execute(
            "ALTER TABLE client_api_assignments "
            "ADD COLUMN assigned_order INTEGER DEFAULT 0"
        )

    # API usage log: one row for every API request attempt. This is intentionally
    # separate from client_activity so usage can be aggregated efficiently by
    # API pool and client without storing tokens or prompt/response content.
    connection.execute("""
        CREATE TABLE IF NOT EXISTS api_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pool_id INTEGER NOT NULL,
            client_id INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY (pool_id) REFERENCES api_pools(id)
        )
    """)

    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_api_usage_created_at ON api_usage(created_at)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_api_usage_pool_created ON api_usage(pool_id, created_at)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_api_usage_client_created ON api_usage(client_id, created_at)"
    )

    connection.commit()

def sync_api_pools():
    connection = get_db()
    create_api_tables(connection)

    for item in API_POOL_CONFIG:
        connection.execute(
            """
            INSERT OR IGNORE INTO api_pools
            (name, provider, api_key_env, model_env, default_model, is_active)
            VALUES (?, ?, ?, ?, ?, 1)
            """,
            (
                item["name"],
                item["provider"],
                item["api_key_env"],
                item["model_env"],
                item["default_model"],
            ),
        )

        connection.execute(
            """
            UPDATE api_pools
            SET provider = ?, api_key_env = ?, model_env = ?,
                default_model = ?, is_active = ?
            WHERE name = ?
            """,
            (
                item["provider"],
                item["api_key_env"],
                item["model_env"],
                item["default_model"],
                1 if os.getenv(item["api_key_env"]) else 0,
                item["name"],
            ),
        )

    # Keep legacy/unconfigured API rows in the database for compatibility,
    # but do not use them for NEW round-robin assignments. Existing client
    # assignments remain untouched and can still resolve their assigned row.
    configured_names = {item["name"] for item in API_POOL_CONFIG}
    placeholders = ",".join("?" for _ in configured_names)
    if placeholders:
        connection.execute(
            f"UPDATE api_pools SET is_active = 0 WHERE name NOT IN ({placeholders})",
            tuple(configured_names),
        )

    connection.commit()

    # Normalize legacy API-pool assignments to the current canonical pool
    # names without deleting or resetting database data. Older WebOM versions
    # used names such as "API A - Groq" / "API B - Gemini". Some of those old
    # rows have incomplete model/key metadata, so matching by env_key alone is
    # not reliable. The provider is the authoritative identity here: a legacy
    # Gemini pool maps to the current Gemini #1 pool, and likewise for Groq and
    # Cerebras. Existing client assignments are moved to the canonical pool.
    canonical_by_provider = {
        item["provider"].strip().lower(): item["name"]
        for item in API_POOL_CONFIG
        if isinstance(item.get("provider"), str) and item["provider"].strip()
    }

    legacy_pools = connection.execute(
        """
        SELECT id, name, provider
        FROM api_pools
        WHERE name NOT IN ({})
        """.format(",".join("?" for _ in configured_names)),
        tuple(configured_names),
    ).fetchall()

    canonical_rows = {
        row["name"]: row
        for row in connection.execute(
            "SELECT id, name FROM api_pools WHERE name IN ({})".format(
                ",".join("?" for _ in configured_names)
            ),
            tuple(configured_names),
        ).fetchall()
    }

    for legacy in legacy_pools:
        provider = legacy["provider"]
        provider_key = provider.strip().lower() if isinstance(provider, str) else ""
        canonical_name = canonical_by_provider.get(provider_key)
        canonical = canonical_rows.get(canonical_name)

        if not canonical or canonical["id"] == legacy["id"]:
            continue

        # Move every assignment that still references the legacy pool.
        connection.execute(
            """
            UPDATE client_api_assignments
            SET primary_pool_id = ?
            WHERE primary_pool_id = ?
            """,
            (canonical["id"], legacy["id"]),
        )
        connection.execute(
            """
            UPDATE client_api_assignments
            SET backup_pool_id = ?
            WHERE backup_pool_id = ?
            """,
            (canonical["id"], legacy["id"]),
        )

    connection.commit()
    connection.close()


def get_active_api_pools():
    connection = get_db()
    pools = connection.execute(
        """
        SELECT *
        FROM api_pools
        WHERE is_active = 1
        ORDER BY id ASC
        """
    ).fetchall()
    connection.close()
    return pools


def get_client_api_assignment(client_id):
    connection = get_db()
    assignment = connection.execute(
        """
        SELECT
            a.client_id,
            a.primary_pool_id,
            a.backup_pool_id,
            p1.name AS primary_name,
            p1.provider AS primary_provider,
            p2.name AS backup_name,
            p2.provider AS backup_provider
        FROM client_api_assignments a
        JOIN api_pools p1 ON p1.id = a.primary_pool_id
        LEFT JOIN api_pools p2 ON p2.id = a.backup_pool_id
        WHERE a.client_id = ?
        """,
        (client_id,),
    ).fetchone()
    connection.close()
    return assignment


def assign_api_to_client(client_id):
    """
    Assign only once. Existing assignments never move.

    With 2 active APIs:
      Client 1 -> API 1, backup API 2
      Client 2 -> API 2, backup API 1
      Client 3 -> API 1, backup API 2
      ...
    """
    existing = get_client_api_assignment(client_id)
    if existing:
        return existing

    pools = get_active_api_pools()
    if not pools:
        return None

    connection = get_db()

    assigned_count = connection.execute(
        "SELECT COUNT(*) AS total FROM client_api_assignments"
    ).fetchone()["total"]

    primary_index = assigned_count % len(pools)
    primary = pools[primary_index]

    backup = None
    if len(pools) > 1:
        backup = pools[(primary_index + 1) % len(pools)]

    connection.execute(
        """
        INSERT INTO client_api_assignments
        (client_id, primary_pool_id, backup_pool_id, assigned_order)
        VALUES (?, ?, ?, ?)
        """,
        (
            client_id,
            primary["id"],
            backup["id"] if backup else None,
            assigned_count + 1,
        ),
    )
    connection.commit()
    connection.close()

    return get_client_api_assignment(client_id)


def ensure_all_client_assignments():
    """
    Give missing assignments to clients in database order.
    This also makes old clients work after the feature is first enabled.
    """
    connection = get_db()
    client_ids = [
        row["id"]
        for row in connection.execute(
            "SELECT id FROM clients ORDER BY id ASC"
        ).fetchall()
    ]
    connection.close()

    for client_id in client_ids:
        assign_api_to_client(client_id)


def get_all_client_api_assignments():
    connection = get_db()
    rows = connection.execute(
        """
        SELECT
            c.id,
            a.primary_pool_id,
            a.backup_pool_id,
            p1.name AS primary_name,
            p1.provider AS primary_provider,
            p2.name AS backup_name,
            p2.provider AS backup_provider
        FROM clients c
        LEFT JOIN client_api_assignments a
            ON a.client_id = c.id
        LEFT JOIN api_pools p1
            ON p1.id = a.primary_pool_id
        LEFT JOIN api_pools p2
            ON p2.id = a.backup_pool_id
        """
    ).fetchall()
    connection.close()
    return {row["id"]: row for row in rows}


def record_api_request(pool_id, client_id):
    """Record one actual API request attempt for usage/quota reporting."""
    connection = get_db()
    connection.execute(
        "INSERT INTO api_usage (pool_id, client_id, created_at) VALUES (?, ?, ?)",
        (pool_id, client_id, now_ist().isoformat()),
    )
    connection.commit()
    connection.close()


def get_api_usage_report():
    """Return API-pool and client usage for the current IST day/month."""
    current = now_ist()
    today = current.strftime("%Y-%m-%d")
    month = current.strftime("%Y-%m")

    connection = get_db()

    api_usage = connection.execute(
        """
        SELECT
            p.id AS pool_id,
            p.name,
            p.provider,
            COALESCE(SUM(CASE WHEN substr(u.created_at, 1, 10) = ? THEN 1 ELSE 0 END), 0) AS today_count,
            COALESCE(SUM(CASE WHEN substr(u.created_at, 1, 7) = ? THEN 1 ELSE 0 END), 0) AS month_count
        FROM api_pools p
        LEFT JOIN api_usage u ON u.pool_id = p.id
        WHERE p.is_active = 1
        GROUP BY p.id, p.name, p.provider
        ORDER BY today_count DESC, month_count DESC, p.id ASC
        """,
        (today, month),
    ).fetchall()

    client_usage = connection.execute(
        """
        SELECT
            c.id AS client_id,
            c.client_code,
            c.company_name,
            COALESCE(SUM(CASE WHEN substr(u.created_at, 1, 10) = ? THEN 1 ELSE 0 END), 0) AS today_count,
            COALESCE(SUM(CASE WHEN substr(u.created_at, 1, 7) = ? THEN 1 ELSE 0 END), 0) AS month_count
        FROM clients c
        LEFT JOIN api_usage u ON u.client_id = c.id
        GROUP BY c.id, c.client_code, c.company_name
        HAVING today_count > 0 OR month_count > 0
        ORDER BY today_count DESC, month_count DESC, c.id ASC
        """,
        (today, month),
    ).fetchall()

    total_today = connection.execute(
        "SELECT COUNT(*) AS total FROM api_usage WHERE substr(created_at, 1, 10) = ?",
        (today,),
    ).fetchone()["total"]
    total_month = connection.execute(
        "SELECT COUNT(*) AS total FROM api_usage WHERE substr(created_at, 1, 7) = ?",
        (month,),
    ).fetchone()["total"]

    demo_today = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM api_usage
        WHERE client_id IS NULL
          AND substr(created_at, 1, 10) = ?
        """,
        (today,),
    ).fetchone()["total"]

    demo_month = connection.execute(
        """
        SELECT COUNT(*) AS total
        FROM api_usage
        WHERE client_id IS NULL
          AND substr(created_at, 1, 7) = ?
        """,
        (month,),
    ).fetchone()["total"]

    connection.close()

    return {
        "api_usage": api_usage,
        "client_usage": client_usage,
        "today": today,
        "month": month,
        "total_today": total_today,
        "total_month": total_month,
        "demo_today": demo_today,
        "demo_month": demo_month,
    }


def get_pool_api_key(pool):
    env_name = pool["api_key_env"]
    if not isinstance(env_name, str) or not env_name.strip():
        raise RuntimeError("AI API key environment variable is not configured.")

    api_key = os.getenv(env_name.strip())
    if not isinstance(api_key, str) or not api_key.strip():
        raise RuntimeError(f"AI API key is missing for {pool['name']}.")

    return api_key.strip()


def get_pool_model(pool):
    # Never pass None to os.getenv(). Older API-pool rows may have no
    # model_env value. In that case, always use the configured default.
    env_name = pool["model_env"]
    if isinstance(env_name, str) and env_name.strip():
        configured_model = os.getenv(env_name.strip())
        if isinstance(configured_model, str) and configured_model.strip():
            return configured_model.strip()

    default_model = pool["default_model"]
    if isinstance(default_model, str) and default_model.strip():
        return default_model.strip()

    raise RuntimeError(f"AI model is not configured for {pool['name']}.")


def call_groq(pool, prompt):
    from groq import Groq

    api_key = get_pool_api_key(pool)
    model = get_pool_model(pool)
    client = Groq(api_key=api_key, timeout=AI_PROVIDER_TIMEOUT)

    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": "You generate honest and natural review suggestions."
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.8,
        max_tokens=700,
    )

    return response.choices[0].message.content.strip()


def call_gemini(pool, prompt):
    """
    Generate Gemini content through Google's official REST generateContent
    endpoint.

    The direct google-genai SDK test works in this environment, but the
    WebOM request was intermittently failing with:
        TypeError: str expected, not NoneType

    Using the documented REST endpoint here removes that SDK-layer failure
    while keeping the same API key, model, prompt, and fallback behavior.
    """
    api_key = get_pool_api_key(pool)
    model = get_pool_model(pool)

    if not isinstance(prompt, str) or not prompt.strip():
        raise RuntimeError("Gemini prompt is empty or invalid.")

    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent"
    )

    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt}
                ],
            }
        ]
    }

    request = Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=AI_PROVIDER_TIMEOUT) as response:
            raw = response.read().decode("utf-8")
    except HTTPError as error:
        try:
            error_body = error.read().decode("utf-8", errors="replace")
        except Exception:
            error_body = str(error)
        raise RuntimeError(
            f"Gemini API HTTP {error.code}: {error_body}"
        ) from error
    except (TimeoutError, socket.timeout) as error:
        raise RuntimeError(
            f"Gemini API timed out after {AI_PROVIDER_TIMEOUT} seconds."
        ) from error
    except URLError as error:
        raise RuntimeError(
            f"Gemini API connection failed: {error.reason}"
        ) from error

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("Gemini returned invalid JSON from the API.") from error

    candidates = result.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        error_info = result.get("error")
        if error_info:
            raise RuntimeError(f"Gemini API error: {error_info}")
        raise RuntimeError("Gemini returned no candidates.")

    parts = candidates[0].get("content", {}).get("parts", [])
    text_parts = [
        part.get("text")
        for part in parts
        if isinstance(part, dict)
        and isinstance(part.get("text"), str)
        and part.get("text").strip()
    ]

    text = "\n".join(text_parts).strip()

    if not text:
        finish_reason = candidates[0].get("finishReason")
        raise RuntimeError(
            f"Gemini returned an empty response"
            f"{f' (finishReason={finish_reason})' if finish_reason else ''}."
        )

    return text


def call_cerebras(pool, prompt):
    from cerebras.cloud.sdk import Cerebras

    api_key = get_pool_api_key(pool)
    model = get_pool_model(pool)
    client = Cerebras(api_key=api_key, timeout=AI_PROVIDER_TIMEOUT)

    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": "You generate honest and natural review suggestions."
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.8,
        max_tokens=700,
    )

    return response.choices[0].message.content.strip()

def parse_review_response(content):
    """Parse the required 3-review JSON array from an AI response.

    Providers are instructed to return only JSON, but some models may wrap
    valid JSON in markdown fences or surrounding text. Strip those harmless
    wrappers before failing the provider.
    """
    if not isinstance(content, str) or not content.strip():
        raise ValueError("AI returned an empty response.")

    cleaned = content.strip()

    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    start = cleaned.find("[")
    end = cleaned.rfind("]")

    if start >= 0 and end > start:
        cleaned = cleaned[start:end + 1]

    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError as error:
        raise ValueError(f"AI returned invalid review JSON: {error}") from error

    if not isinstance(value, list) or len(value) != 3:
        raise ValueError("AI did not return exactly 3 reviews.")

    reviews = [
        review.strip()
        for review in value
        if isinstance(review, str) and review.strip()
    ]

    if len(reviews) != 3:
        raise ValueError("Invalid review format.")

    return reviews


def review_language_mix_is_valid(reviews):
    """Validate the required output: English, English, Hindi (Devanagari)."""
    if not isinstance(reviews, list) or len(reviews) != 3:
        return False

    english_reviews = reviews[:2]
    hindi_review = reviews[2]

    if not all(isinstance(review, str) and review.strip() for review in english_reviews):
        return False
    if not isinstance(hindi_review, str) or not hindi_review.strip():
        return False

    # Review 3 must contain a meaningful amount of Devanagari text.
    # This allows normal brand/service names in English without accepting
    # Roman Hindi as the Hindi suggestion.
    devanagari_count = len(re.findall(r"[\u0900-\u097F]", hindi_review))
    hindi_letters = len(re.findall(r"[\u0900-\u097F]", hindi_review))
    latin_letters = len(re.findall(r"[A-Za-z]", hindi_review))

    if devanagari_count < 8:
        return False
    if hindi_letters < max(8, latin_letters):
        return False

    # The first two suggestions should primarily be English. Allow business
    # names/brand words, but reject a response that is clearly Hindi.
    for review in english_reviews:
        devanagari = len(re.findall(r"[\u0900-\u097F]", review))
        latin = len(re.findall(r"[A-Za-z]", review))
        if devanagari > 5 and devanagari >= latin:
            return False

    return True


def call_ai_pool(pool, prompt):
    provider = pool["provider"].lower()

    if provider == "groq":
        return call_groq(pool, prompt)

    if provider == "gemini":
        return call_gemini(pool, prompt)

    if provider == "cerebras":
        return call_cerebras(pool, prompt)

    raise RuntimeError(f"Unsupported AI provider: {provider}")



GOOGLE_PLACE_SEARCH_RADIUS_METERS = 250.0
GOOGLE_PLACE_MAX_RESULTS = 5


def normalize_business_name(value):
    """Normalize a business name for local matching."""
    value = str(value or "").lower().strip()
    value = value.replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def business_name_similarity(name_a, name_b):
    """Return a simple 0..1 similarity score for two business names."""
    a = normalize_business_name(name_a)
    b = normalize_business_name(name_b)

    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.95

    a_words = set(a.split())
    b_words = set(b.split())
    if not a_words or not b_words:
        return 0.0

    intersection = len(a_words & b_words)
    union = len(a_words | b_words)
    return intersection / union if union else 0.0


def calculate_distance_meters(lat1, lng1, lat2, lng2):
    """Calculate straight-line distance between two coordinates."""
    from math import radians, sin, cos, sqrt, atan2

    earth_radius = 6371000.0
    lat1 = radians(float(lat1))
    lng1 = radians(float(lng1))
    lat2 = radians(float(lat2))
    lng2 = radians(float(lng2))

    dlat = lat2 - lat1
    dlng = lng2 - lng1

    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlng / 2) ** 2
    c = 2 * atan2(sqrt(a), sqrt(max(0.0, 1.0 - a)))
    return earth_radius * c


def extract_coordinates_from_google_url(google_business_url):
    """Extract latitude/longitude from common Google Maps URL formats."""
    raw_url = (google_business_url or "").strip()
    if not raw_url:
        return None, None

    # Example: .../@23.1150375,70.0292187,17z/...
    match = re.search(
        r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)",
        raw_url,
    )
    if match:
        return float(match.group(1)), float(match.group(2))

    # Google Maps internal data commonly contains !3dLAT!4dLNG.
    match = re.search(
        r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)",
        raw_url,
    )
    if match:
        return float(match.group(1)), float(match.group(2))

    # Some URLs contain !2dLNG!3dLAT. Keep the order correct here.
    match = re.search(
        r"!2d(-?\d+(?:\.\d+)?)!3d(-?\d+(?:\.\d+)?)",
        raw_url,
    )
    if match:
        longitude = float(match.group(1))
        latitude = float(match.group(2))
        return latitude, longitude

    return None, None


def extract_direct_place_id_from_google_url(google_business_url):
    """Extract a Place ID if Google already included one in the URL."""
    raw_url = (google_business_url or "").strip()
    if not raw_url:
        return None

    parsed = urlparse(raw_url)
    query_params = parse_qs(parsed.query)

    for key in ("query_place_id", "place_id", "placeid"):
        values = query_params.get(key, [])
        if values and values[0].strip():
            return values[0].strip()

    return None


def extract_google_business_query(google_business_url, company_name=""):
    """Extract query, Place ID and coordinates from a Google Search/Maps URL."""
    raw_url = (google_business_url or "").strip()
    if not raw_url:
        raise ValueError("Google Business / Google Maps URL is required.")

    parsed = urlparse(raw_url)
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = (
        host == "google.com"
        or host.endswith(".google.com")
        or host == "google.co.in"
        or host.endswith(".google.co.in")
    )
    if not allowed:
        raise ValueError("Please paste a valid Google Search or Google Maps business URL.")

    query_params = parse_qs(parsed.query)
    direct_place_id = extract_direct_place_id_from_google_url(raw_url)
    latitude, longitude = extract_coordinates_from_google_url(raw_url)

    # Prefer the Company Name entered by the admin because it is the business
    # identity we will verify against the Google Places results.
    query = str(company_name or "").strip()

    if not query:
        for key in ("q", "query"):
            values = query_params.get(key, [])
            if values and values[0].strip():
                query = values[0].strip()
                break

    if not query:
        path = unquote(parsed.path or "")
        parts = [
            unquote(part).replace("+", " ").strip()
            for part in path.split("/")
            if part.strip()
        ]

        for index, part in enumerate(parts):
            if part.lower() in {"place", "search"} and index + 1 < len(parts):
                candidate = parts[index + 1].strip()
                if candidate:
                    query = candidate
                    break

        if not query and parts:
            candidate = parts[-1].strip()
            if candidate and candidate.lower() not in {"maps", "search", "place"}:
                query = candidate

    if not query and not direct_place_id:
        raise ValueError(
            "Could not find the business name in this Google URL. "
            "Please enter the Company Name and paste the full Google Search/Maps URL."
        )

    return {
        "query": query,
        "place_id": direct_place_id,
        "latitude": latitude,
        "longitude": longitude,
    }


def resolve_google_review_link(google_business_url, company_name=""):
    """Resolve a Google business URL to the correct Place ID and review URL."""
    if not GOOGLE_MAPS_API_KEY:
        raise RuntimeError("GOOGLE_MAPS_API_KEY is missing in the .env file.")

    details = extract_google_business_query(
        google_business_url,
        company_name=company_name,
    )

    direct_place_id = details["place_id"]
    target_latitude = details["latitude"]
    target_longitude = details["longitude"]
    query = details["query"]

    # If Google itself already gave us a Place ID in the supplied URL, trust
    # that explicit identifier and do not make another Places request.
    if direct_place_id:
        place_id = direct_place_id
        review_url = f"https://search.google.com/local/writereview?placeid={place_id}"
        return place_id, review_url

    endpoint = "https://places.googleapis.com/v1/places:searchText"

    payload_data = {
        "textQuery": query,
        "pageSize": GOOGLE_PLACE_MAX_RESULTS,
    }

    # When the Maps URL contains coordinates, bias the Places search around
    # that exact map area. This prevents another business with the same name
    # in a different city/area from being selected.
    if target_latitude is not None and target_longitude is not None:
        payload_data["locationBias"] = {
            "circle": {
                "center": {
                    "latitude": target_latitude,
                    "longitude": target_longitude,
                },
                "radius": GOOGLE_PLACE_SEARCH_RADIUS_METERS,
            }
        }

    payload = json.dumps(payload_data).encode("utf-8")
    api_request = Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
            "X-Goog-FieldMask": "places.id,places.displayName,places.location",
        },
    )

    try:
        with urlopen(api_request, timeout=20) as response:
            raw = response.read().decode("utf-8")
    except HTTPError as error:
        try:
            error_body = error.read().decode("utf-8", errors="replace")
        except Exception:
            error_body = str(error)
        raise RuntimeError(
            f"Google Places API HTTP {error.code}: {error_body}"
        ) from error
    except URLError as error:
        raise RuntimeError(
            f"Google Places API connection failed: {error.reason}"
        ) from error

    try:
        result = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("Google Places API returned invalid JSON.") from error

    places = result.get("places")
    if not isinstance(places, list) or not places:
        error_info = result.get("error")
        if error_info:
            raise RuntimeError(f"Google Places API error: {error_info}")
        raise RuntimeError("No matching Google business was found for this URL.")

    candidates = []
    for place in places:
        if not isinstance(place, dict):
            continue

        candidate_id = place.get("id")
        display_name = place.get("displayName") or {}
        candidate_name = display_name.get("text") if isinstance(display_name, dict) else ""
        location = place.get("location") or {}

        if not isinstance(candidate_id, str) or not candidate_id.strip():
            continue

        candidate_lat = location.get("latitude")
        candidate_lng = location.get("longitude")
        distance_meters = None

        if (
            target_latitude is not None
            and target_longitude is not None
            and isinstance(candidate_lat, (int, float))
            and isinstance(candidate_lng, (int, float))
        ):
            distance_meters = calculate_distance_meters(
                target_latitude,
                target_longitude,
                candidate_lat,
                candidate_lng,
            )

        name_score = business_name_similarity(company_name or query, candidate_name)

        # A nearby exact/similar business should beat a distant same-name result.
        if distance_meters is not None:
            distance_score = max(
                0.0,
                1.0 - (distance_meters / GOOGLE_PLACE_SEARCH_RADIUS_METERS),
            )
            combined_score = (name_score * 0.70) + (distance_score * 0.30)
        else:
            distance_score = 0.0
            combined_score = name_score

        candidates.append({
            "id": candidate_id.strip(),
            "name": candidate_name.strip(),
            "name_score": name_score,
            "distance_meters": distance_meters,
            "combined_score": combined_score,
        })

    if not candidates:
        raise RuntimeError("Google Places API did not return usable business results.")

    candidates.sort(
        key=lambda item: (
            item["combined_score"],
            item["name_score"],
            -item["distance_meters"] if item["distance_meters"] is not None else 0,
        ),
        reverse=True,
    )

    best = candidates[0]
    distance = best["distance_meters"]
    name_score = best["name_score"]

    # Strong safety checks. Do not blindly accept the first Google result.
    if distance is not None:
        if distance > GOOGLE_PLACE_SEARCH_RADIUS_METERS:
            raise RuntimeError(
                f"Google found a business named '{best['name']}', but it is "
                f"{round(distance)} meters away from the location in the URL. "
                "Please check the Company Name and Google Maps URL."
            )

        if name_score < 0.70:
            raise RuntimeError(
                f"Google found '{best['name']}', but it does not closely match "
                f"the Company Name '{company_name or query}'. Please check the details."
            )
    elif name_score < 0.90:
        raise RuntimeError(
            f"Google found '{best['name']}', but the business name could not be "
            "verified strongly enough. Please paste a more specific Google Maps URL."
        )

    place_id = best["id"]
    review_url = f"https://search.google.com/local/writereview?placeid={place_id}"
    return place_id, review_url

def init_db():
    connection = get_db()
    connection.execute("""
        CREATE TABLE IF NOT EXISTS admin_login_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ip_address TEXT NOT NULL,
            username TEXT NOT NULL,
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            blocked_until TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(ip_address, username)
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS idx_admin_login_blocked ON admin_login_attempts(blocked_until)")


    create_api_tables(connection)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS client_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE CASCADE
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_code TEXT UNIQUE,
            company_name TEXT NOT NULL,
            company_slug TEXT NOT NULL UNIQUE,
            business_service TEXT,
            logo_url TEXT,
            google_review_url TEXT NOT NULL,
            client_phone TEXT,
            payment_status TEXT DEFAULT 'Pending',
            last_payment_amount INTEGER,
            last_payment_date TEXT,
            client_email TEXT,
            client_password_hash TEXT,
            plan_days INTEGER DEFAULT 365,
            valid_until TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_active INTEGER DEFAULT 1
        )
    """)

    columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(clients)").fetchall()
    }

    if "client_code" not in columns:
        connection.execute("ALTER TABLE clients ADD COLUMN client_code TEXT")

    if "business_service" not in columns:
        connection.execute("ALTER TABLE clients ADD COLUMN business_service TEXT")

    if "payment_status" not in columns:
        connection.execute("ALTER TABLE clients ADD COLUMN payment_status TEXT DEFAULT 'Pending'")
    if "last_payment_amount" not in columns:
        connection.execute("ALTER TABLE clients ADD COLUMN last_payment_amount INTEGER")
    if "last_payment_date" not in columns:
        connection.execute("ALTER TABLE clients ADD COLUMN last_payment_date TEXT")

    if "client_phone" not in columns:
        connection.execute("ALTER TABLE clients ADD COLUMN client_phone TEXT")

    if "client_email" not in columns:
        connection.execute("ALTER TABLE clients ADD COLUMN client_email TEXT")
    if "client_password_hash" not in columns:
        connection.execute(
            "ALTER TABLE clients ADD COLUMN client_password_hash TEXT"
        )
    if "plan_days" not in columns:
        connection.execute(
            "ALTER TABLE clients ADD COLUMN plan_days INTEGER DEFAULT 365"
        )
    if "valid_until" not in columns:
        connection.execute(
            "ALTER TABLE clients ADD COLUMN valid_until TEXT"
        )

    if "google_business_url" not in columns:
        connection.execute(
            "ALTER TABLE clients ADD COLUMN google_business_url TEXT"
        )
    if "google_place_id" not in columns:
        connection.execute(
            "ALTER TABLE clients ADD COLUMN google_place_id TEXT"
        )

    # Purane clients ko bhi unique human-readable Client ID do.
    existing_without_code = connection.execute(
        "SELECT id FROM clients WHERE client_code IS NULL OR client_code = '' ORDER BY id"
    ).fetchall()
    for old_client in existing_without_code:
        generated_code = f"WEB-{int(old_client['id']):04d}"
        connection.execute(
            "UPDATE clients SET client_code = ? WHERE id = ?",
            (generated_code, old_client["id"]),
        )

    # Purane clients ke liye expiry date set karo, taaki unka countdown chale.
    old_clients = connection.execute(
        "SELECT id, plan_days FROM clients WHERE valid_until IS NULL OR valid_until = ''"
    ).fetchall()
    for old_client in old_clients:
        plan_days = int(old_client["plan_days"] or 365)
        expiry = now_utc() + timedelta(days=plan_days)
        connection.execute(
            "UPDATE clients SET valid_until = ? WHERE id = ?",
            (expiry.isoformat(), old_client["id"]),
        )

    connection.commit()
    connection.close()



ADMIN_LOGIN_MAX_ATTEMPTS = 5
ADMIN_LOGIN_LOCK_MINUTES = 15


def get_request_ip():
    return (request.remote_addr or "unknown").strip()[:100]


def get_admin_login_lock(connection, ip_address, username):
    # The lock is enforced by IP first, so changing the username cannot bypass it.
    # The username is still stored with the attempt record for audit/account tracking.
    rows = connection.execute(
        "SELECT failed_attempts, blocked_until FROM admin_login_attempts "
        "WHERE ip_address = ? AND blocked_until IS NOT NULL",
        (ip_address,),
    ).fetchall()

    active_attempts = 0
    active_blocked_until = None
    expired_ids = []

    for row in rows:
        blocked_until = row["blocked_until"]
        blocked_time = parse_date(blocked_until)
        if blocked_time and now_utc() < blocked_time:
            active_attempts = max(active_attempts, int(row["failed_attempts"] or 0))
            if active_blocked_until is None or blocked_time > parse_date(active_blocked_until):
                active_blocked_until = blocked_until
        else:
            expired_ids.append(row)

    if expired_ids:
        connection.execute(
            "UPDATE admin_login_attempts SET failed_attempts = 0, blocked_until = NULL "
            "WHERE ip_address = ?",
            (ip_address,),
        )
        connection.commit()

    if active_blocked_until:
        return active_attempts, active_blocked_until

    row = connection.execute(
        "SELECT failed_attempts FROM admin_login_attempts "
        "WHERE ip_address = ? AND username = ?",
        (ip_address, username),
    ).fetchone()
    return (int(row["failed_attempts"] or 0), None) if row else (0, None)


def record_admin_login_failure(connection, ip_address, username):
    failed_attempts, blocked_until = get_admin_login_lock(connection, ip_address, username)
    if blocked_until:
        return failed_attempts, blocked_until
    failed_attempts += 1
    now_value = now_utc().isoformat()
    if failed_attempts >= ADMIN_LOGIN_MAX_ATTEMPTS:
        new_blocked_until = (now_utc() + timedelta(minutes=ADMIN_LOGIN_LOCK_MINUTES)).isoformat()
        connection.execute("""
            INSERT INTO admin_login_attempts (ip_address, username, failed_attempts, blocked_until, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(ip_address, username) DO UPDATE SET
                failed_attempts = excluded.failed_attempts, blocked_until = excluded.blocked_until, updated_at = excluded.updated_at
        """, (ip_address, username, failed_attempts, new_blocked_until, now_value))
        connection.commit()
        return failed_attempts, new_blocked_until
    connection.execute("""
        INSERT INTO admin_login_attempts (ip_address, username, failed_attempts, blocked_until, updated_at)
        VALUES (?, ?, ?, NULL, ?)
        ON CONFLICT(ip_address, username) DO UPDATE SET
            failed_attempts = excluded.failed_attempts, blocked_until = NULL, updated_at = excluded.updated_at
    """, (ip_address, username, failed_attempts, now_value))
    connection.commit()
    return failed_attempts, None


def reset_admin_login_failures(connection, ip_address, username):
    # Lockout is enforced at IP level, so a successful admin login must clear
    # every failed-login record for this IP, not only the exact username row.
    # This prevents old failed attempts from carrying over after a successful login.
    connection.execute(
        "DELETE FROM admin_login_attempts WHERE ip_address = ?",
        (ip_address,),
    )
    connection.commit()


def format_lock_remaining(blocked_until):
    blocked_time = parse_date(blocked_until)
    if blocked_time is None:
        return f"{ADMIN_LOGIN_LOCK_MINUTES} minutes"
    seconds = max(0, int((blocked_time - now_utc()).total_seconds()))
    minutes = (seconds + 59) // 60
    return "less than 1 minute" if minutes <= 1 else f"{minutes} minutes"

def admin_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if not session.get("admin_logged_in"):
            return redirect(url_for("login"))
        return function(*args, **kwargs)
    return wrapper


def client_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if not session.get("client_logged_in"):
            return redirect(url_for("client_login"))
        return function(*args, **kwargs)
    return wrapper


@app.route("/")
def home():
    # Send both company numbers from the server. The website contains no
    # hard-coded company phone numbers.
    whatsapp_number_1, whatsapp_number_2 = get_company_whatsapp_numbers()
    order_whatsapp_number = whatsapp_number_1 or whatsapp_number_2
    return render_template(
        "index.html",
        whatsapp_number_1=whatsapp_number_1,
        whatsapp_number_2=whatsapp_number_2,
        order_whatsapp_number=order_whatsapp_number,
    )


@app.route("/webom-control-7fK92", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        ip_address = get_request_ip()
        connection = get_db()
        failed_attempts, blocked_until = get_admin_login_lock(connection, ip_address, username)
        if blocked_until:
            remaining = format_lock_remaining(blocked_until)
            connection.close()
            flash(f"Too many failed login attempts. Please try again in {remaining}.")
            return render_template("login.html")
        valid_credentials = (secrets.compare_digest(username, ADMIN_USERNAME) and check_password_hash(ADMIN_PASSWORD_HASH, password))
        if valid_credentials:
            reset_admin_login_failures(connection, ip_address, username)
            connection.close()
            session.clear()
            session["admin_logged_in"] = True
            return redirect(url_for("dashboard"))
        failed_attempts, new_blocked_until = record_admin_login_failure(connection, ip_address, username)
        connection.close()
        if new_blocked_until:
            flash(f"Too many failed login attempts. Admin login is blocked for {ADMIN_LOGIN_LOCK_MINUTES} minutes.")
        else:
            remaining_attempts = max(0, ADMIN_LOGIN_MAX_ATTEMPTS - failed_attempts)
            flash(f"Invalid username or password. {remaining_attempts} attempt(s) remaining.")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/client-login", methods=["GET", "POST"])
def client_login():
    if request.method == "POST":
        identifier_raw = request.form.get("identifier", "").strip()
        password = request.form.get("password", "")
        identifier = normalize_login_identifier(identifier_raw)
        client = None

        connection = get_db()
        if "@" in identifier:
            client = connection.execute(
                "SELECT * FROM clients WHERE lower(client_email) = ?",
                (identifier,)
            ).fetchone()
        else:
            rows = connection.execute(
                "SELECT * FROM clients WHERE client_phone IS NOT NULL AND client_phone != ''"
            ).fetchall()
            for row in rows:
                if normalized_phone_for_login(row["client_phone"]) == identifier:
                    client = row
                    break
        connection.close()

        # IMPORTANT: Expired client ko login se block nahi karna.
        if (
            client
            and client["client_password_hash"]
            and check_password_hash(client["client_password_hash"], password)
        ):
            session.clear()
            session["client_logged_in"] = True
            session["client_id"] = client["id"]
            return redirect(url_for("client_dashboard"))

        flash("Email/mobile number ya password galat hai.")

    return render_template("client-login.html")


@app.route("/client-logout")
def client_logout():
    session.clear()
    return redirect(url_for("client_login"))


@app.route("/client-change-password", methods=["POST"])
@client_required
def client_change_password():
    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")

    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (session["client_id"],)
    ).fetchone()

    if not client:
        connection.close()
        session.clear()
        return redirect(url_for("client_login"))

    if not check_password_hash(client["client_password_hash"], current_password):
        connection.close()
        flash("Current password is wrong.")
        return redirect(url_for("client_dashboard"))

    if len(new_password) < 6:
        connection.close()
        flash("New password must be at least 6 characters.")
        return redirect(url_for("client_dashboard"))

    if new_password != confirm_password:
        connection.close()
        flash("New password and confirmation do not match.")
        return redirect(url_for("client_dashboard"))

    connection.execute(
        "UPDATE clients SET client_password_hash = ? WHERE id = ?",
        (generate_password_hash(new_password), client["id"]),
    )
    connection.commit()
    connection.close()

    flash("Password changed successfully.")
    return redirect(url_for("client_dashboard"))


@app.route("/client-dashboard")
@client_required
def client_dashboard():
    sync_expired_payments()
    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?",
        (session["client_id"],)
    ).fetchone()
    connection.close()

    if not client:
        session.clear()
        return redirect(url_for("client_login"))

    review_page_url = url_for(
        "client_page",
        company_slug=client["company_slug"],
        _external=True
    )

    whatsapp_number = get_company_whatsapp_order_number()
    whatsapp_message = (
        "Hello Webom AI, I want to extend my subscription.\n\n"
        f"Client ID: {client['client_code']}\n"
        f"Business Name: {client['company_name']}\n"
        f"Login Email: {client['client_email'] or 'Not set'}\n"
        f"Login Mobile: {client['client_phone'] or 'Not set'}\n"
        "Please extend my subscription. I will coordinate the payment and renewal with you on WhatsApp."
    )
    from urllib.parse import quote, urlparse, parse_qs, unquote
    whatsapp_extend_url = f"https://wa.me/{whatsapp_number}?text={quote(whatsapp_message)}"

    return render_template(
        "client-dashboard.html",
        client=client,
        review_page_url=review_page_url,
        whatsapp_extend_url=whatsapp_extend_url,
        status=client_status(client),
    )


@app.route("/admin")
@admin_required
def dashboard():
    sync_expired_payments()
    sync_api_pools()
    ensure_all_client_assignments()

    connection = get_db()
    clients = connection.execute(
        "SELECT * FROM clients ORDER BY id DESC"
    ).fetchall()
    connection.close()

    total_clients = len(clients)
    active_clients = sum(1 for c in clients if client_status(c) == "Active")
    expired_clients = total_clients - active_clients
    pending_payments = sum(
        1 for c in clients
        if (c["payment_status"] or "Pending") != "Paid"
    )
    total_revenue = sum(
        (c["last_payment_amount"] or 0)
        for c in clients
        if (c["payment_status"] or "") == "Paid"
    )
    expiring_soon = sum(
        1 for c in clients
        if client_status(c) == "Active"
        and days_left(c) <= 7
    )

    api_assignments = get_all_client_api_assignments()

    return render_template(
        "dashboard.html",
        clients=clients,
        client_status=client_status,
        days_left=days_left,
        is_plan_expired=is_plan_expired,
        total_clients=total_clients,
        active_clients=active_clients,
        expired_clients=expired_clients,
        pending_payments=pending_payments,
        total_revenue=total_revenue,
        expiring_soon=expiring_soon,
        api_assignments=api_assignments,
    )


@app.route("/admin/api-usage")
@admin_required
def api_usage():
    usage = get_api_usage_report()
    return render_template(
        "api-usage.html",
        **usage,
    )




@app.route("/admin/resolve-google-review", methods=["POST"])
@admin_required
def resolve_google_review():
    data = request.get_json(silent=True) or {}
    google_business_url = str(data.get("google_business_url", "")).strip()
    company_name = str(data.get("company_name", "")).strip()

    if not google_business_url:
        return {"success": False, "error": "Google Business / Google Maps URL is required."}, 400

    if not company_name:
        return {"success": False, "error": "Company Name is required to verify the correct Google business."}, 400

    try:
        place_id, review_url = resolve_google_review_link(
            google_business_url,
            company_name=company_name,
        )
        return {
            "success": True,
            "place_id": place_id,
            "google_review_url": review_url,
        }
    except Exception as error:
        print(f"Google review link resolution failed: {error}")
        return {"success": False, "error": str(error)}, 400

@app.route("/admin/add-client", methods=["GET", "POST"])
@admin_required
def add_client():
    suggested_client_code = next_client_code()

    if request.method == "POST":
        client_code = request.form.get("client_code", "").strip().upper() or suggested_client_code
        company_name = request.form.get("company_name", "").strip()
        business_service = request.form.get("business_service", "").strip()
        company_slug = make_company_slug(company_name, client_code)
        google_business_url = request.form.get("google_business_url", "").strip()
        google_place_id = request.form.get("google_place_id", "").strip()
        google_review_url = request.form.get("google_review_url", "").strip()
        client_phone = request.form.get("client_phone", "").strip()
        logo_url = request.form.get("logo_url", "").strip()
        client_email = request.form.get("client_email", "").strip().lower()
        client_password = request.form.get("client_password", "")
        plan_days_text = request.form.get("plan_days", "365").strip()

        if not client_code or not company_name or not business_service or not google_business_url or not google_place_id or not google_review_url:
            flash("Client ID, company name, business service, Google Business URL and generated Google Review Link are required.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if not client_email and not client_phone:
            flash("Enter at least one client login method: email or mobile number.")
            return render_template("add-client.html", suggested_client_code=client_code)

        expected_review_url = f"https://search.google.com/local/writereview?placeid={google_place_id}"
        if google_review_url != expected_review_url:
            flash("Invalid Google review link. Generate the review link again.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if not re.fullmatch(r"WEB-\d{4,}", client_code):
            flash("Client ID must use the format WEB-0001. You can change the number as needed.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if client_phone and not re.fullmatch(r"\+?[0-9 ()-]{8,20}", client_phone):
            flash("Enter a valid client mobile number.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if client_email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", client_email):
            flash("Enter a valid client work email.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if len(client_password) < 6:
            flash("Client password must be at least 6 characters.")
            return render_template("add-client.html", suggested_client_code=client_code)

        try:
            plan_days = int(plan_days_text)
            if plan_days < 1:
                raise ValueError
        except ValueError:
            flash("Plan validity must be at least 1 day.")
            return render_template("add-client.html", suggested_client_code=client_code)

        valid_until = (now_utc() + timedelta(days=plan_days)).isoformat()
        connection = get_db()
        try:
            if client_email:
                existing_email = connection.execute(
                    "SELECT id FROM clients WHERE lower(client_email) = ?", (client_email,)
                ).fetchone()
                if existing_email:
                    flash("This client email is already in use.")
                    return render_template("add-client.html", suggested_client_code=client_code)

            if client_phone:
                phone_norm = normalized_phone_for_login(client_phone)
                rows = connection.execute(
                    "SELECT id, client_phone FROM clients WHERE client_phone IS NOT NULL AND client_phone != ''"
                ).fetchall()
                if any(normalized_phone_for_login(row["client_phone"]) == phone_norm for row in rows):
                    flash("This client mobile number is already in use.")
                    return render_template("add-client.html", suggested_client_code=client_code)

            connection.execute("""
                INSERT INTO clients
                (client_code, company_name, company_slug, business_service, logo_url,
                 google_business_url, google_place_id, google_review_url,
                 client_phone, payment_status, last_payment_amount, last_payment_date,
                 client_email, client_password_hash, plan_days, valid_until)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                client_code, company_name, company_slug, business_service, logo_url,
                google_business_url, google_place_id, google_review_url,
                client_phone, 'Pending', None, None, client_email,
                generate_password_hash(client_password), plan_days, valid_until,
            ))
            connection.commit()
            new_client = connection.execute(
                "SELECT id FROM clients WHERE client_code = ?", (client_code,)
            ).fetchone()
            if new_client:
                assign_api_to_client(new_client["id"])
            flash("Client created successfully.")
            return redirect(url_for("dashboard"))
        except sqlite3.IntegrityError:
            connection.rollback()
            flash("This Client ID is already in use.")
        finally:
            connection.close()

        return render_template("add-client.html", suggested_client_code=client_code)

    return render_template("add-client.html", suggested_client_code=suggested_client_code)


@app.route("/admin/edit-client/<int:client_id>", methods=["GET", "POST"])
@admin_required
def edit_client(client_id):
    connection = get_db()
    client = connection.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
    if not client:
        connection.close()
        abort(404)

    if request.method == "POST":
        client_code = request.form.get("client_code", "").strip().upper()
        company_name = request.form.get("company_name", "").strip()
        business_service = request.form.get("business_service", "").strip()
        google_business_url = request.form.get("google_business_url", "").strip()
        google_place_id = request.form.get("google_place_id", "").strip()
        google_review_url = request.form.get("google_review_url", "").strip()
        client_phone = request.form.get("client_phone", "").strip()
        client_email = request.form.get("client_email", "").strip().lower()
        logo_url = request.form.get("logo_url", "").strip()

        if not client_code or not company_name or not business_service or not google_business_url or not google_place_id or not google_review_url:
            connection.close()
            flash("Client ID, company name, business service, Google Business URL and generated Google Review Link are required.")
            return render_template("edit-client.html", client=client)

        if not client_email and not client_phone:
            connection.close()
            flash("Enter at least one client login method: email or mobile number.")
            return render_template("edit-client.html", client=client)

        expected_review_url = f"https://search.google.com/local/writereview?placeid={google_place_id}"
        if google_review_url != expected_review_url:
            connection.close()
            flash("Invalid Google review link. Generate the review link again.")
            return render_template("edit-client.html", client=client)

        if not re.fullmatch(r"WEB-\d{4,}", client_code):
            connection.close()
            flash("Client ID must use the format WEB-0001.")
            return render_template("edit-client.html", client=client)

        if client_phone and not re.fullmatch(r"\+?[0-9 ()-]{8,20}", client_phone):
            connection.close()
            flash("Enter a valid client mobile number.")
            return render_template("edit-client.html", client=client)

        if client_email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", client_email):
            connection.close()
            flash("Enter a valid client work email.")
            return render_template("edit-client.html", client=client)

        try:
            if client_email:
                existing_email = connection.execute(
                    "SELECT id FROM clients WHERE lower(client_email) = ? AND id != ?",
                    (client_email, client_id)
                ).fetchone()
                if existing_email:
                    connection.close()
                    flash("This client email is already in use.")
                    return render_template("edit-client.html", client=client)

            if client_phone:
                phone_norm = normalized_phone_for_login(client_phone)
                rows = connection.execute(
                    "SELECT id, client_phone FROM clients WHERE client_phone IS NOT NULL AND client_phone != '' AND id != ?",
                    (client_id,)
                ).fetchall()
                if any(normalized_phone_for_login(row["client_phone"]) == phone_norm for row in rows):
                    connection.close()
                    flash("This client mobile number is already in use.")
                    return render_template("edit-client.html", client=client)

            connection.execute("""
                UPDATE clients
                SET client_code = ?, company_name = ?, company_slug = ?,
                    business_service = ?, google_business_url = ?, google_place_id = ?,
                    google_review_url = ?, client_phone = ?, client_email = ?, logo_url = ?
                WHERE id = ?
            """, (
                client_code, company_name, make_company_slug(company_name, client_code),
                business_service, google_business_url, google_place_id,
                google_review_url, client_phone, client_email, logo_url, client_id,
            ))
            connection.commit()
            flash("Client details updated successfully.")
            return redirect(url_for("dashboard"))
        except sqlite3.IntegrityError:
            connection.rollback()
            flash("This Client ID is already in use.")
            return render_template("edit-client.html", client=client)
        finally:
            connection.close()

    connection.close()
    return render_template("edit-client.html", client=client)


@app.route("/admin/client-history/<int:client_id>")
@admin_required
def client_history(client_id):
    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (client_id,)
    ).fetchone()
    activities = connection.execute(
        "SELECT * FROM client_activity WHERE client_id = ? ORDER BY id DESC",
        (client_id,),
    ).fetchall()
    connection.close()

    if not client:
        abort(404)

    return render_template("client-history.html", client=client, activities=activities)


@app.route("/admin/onboard-client/<int:client_id>")
@admin_required
def onboard_client(client_id):
    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (client_id,)
    ).fetchone()
    connection.close()

    if not client:
        abort(404)

    plan_name = "Normal Plan"
    plan_price = 700
    if client["plan_days"] and client["plan_days"] > 30:
        plan_name = "Custom Plan"
    review_page_url = url_for(
        "client_page", company_slug=client["company_slug"], _external=True
    )
    login_url = url_for("client_login", _external=True)
    qr_url = url_for(
        "download_qr", client_id=client["id"], _external=True
    )

    return render_template(
        "onboard-client.html",
        client=client,
        plan_name=plan_name,
        plan_price=plan_price,
        review_page_url=review_page_url,
        login_url=login_url,
        qr_url=qr_url,
    )


@app.route("/admin/confirm-payment/<int:client_id>", methods=["POST"])
@admin_required
def confirm_payment(client_id):
    amount_text = request.form.get("payment_amount", "").strip()
    try:
        amount = int(amount_text)
        if amount <= 0:
            raise ValueError
    except ValueError:
        flash("Enter a valid payment amount.")
        return redirect(url_for("dashboard"))

    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (client_id,)
    ).fetchone()
    if not client:
        connection.close()
        abort(404)

    connection.execute(
        """
        UPDATE clients
        SET payment_status = 'Paid',
            last_payment_amount = ?,
            last_payment_date = ?
        WHERE id = ?
        """,
        (amount, now_utc().isoformat(), client_id),
    )
    connection.commit()
    connection.close()
    log_client_activity(client_id, "Payment Received", f"₹{amount}")

    flash(f"Payment marked as Paid for {client['company_name']}.")
    return redirect(url_for("dashboard"))


@app.route("/admin/reset-client-password/<int:client_id>", methods=["POST"])
@admin_required
def reset_client_password(client_id):
    new_password = request.form.get("new_password", "")
    if len(new_password) < 6:
        flash("New password must be at least 6 characters.")
        return redirect(url_for("dashboard"))

    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (client_id,)
    ).fetchone()

    if not client:
        connection.close()
        abort(404)

    connection.execute(
        "UPDATE clients SET client_password_hash = ? WHERE id = ?",
        (generate_password_hash(new_password), client_id),
    )
    connection.commit()

    clients = connection.execute(
        "SELECT * FROM clients ORDER BY id DESC"
    ).fetchall()
    connection.close()

    log_client_activity(client_id, "Password Reset", "Client password was changed by Admin.")
    flash(f"Password updated for {client['company_name']}.")
    return redirect(url_for("dashboard"))


@app.route("/admin/extend-client/<int:client_id>", methods=["POST"])
@admin_required
def extend_client(client_id):
    try:
        extra_days = int(request.form.get("extra_days", "0"))
        if extra_days < 1:
            raise ValueError
    except ValueError:
        flash("Extra days must be at least 1.")
        return redirect(url_for("dashboard"))

    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (client_id,)
    ).fetchone()

    if not client:
        connection.close()
        abort(404)

    current_expiry = parse_date(client["valid_until"])
    start_from = max(current_expiry or now_utc(), now_utc())
    new_expiry = start_from + timedelta(days=extra_days)

    connection.execute(
        """
        UPDATE clients
        SET valid_until = ?, plan_days = COALESCE(plan_days, 0) + ?,
            is_active = 1
        WHERE id = ?
        """,
        (new_expiry.isoformat(), extra_days, client_id),
    )
    connection.commit()
    connection.close()
    log_client_activity(client_id, "Subscription Extended", f"+{extra_days} days")

    flash(f"Client ki validity {extra_days} din badha di gayi.")
    return redirect(url_for("dashboard"))



@app.route("/admin/set-days/<int:client_id>", methods=["POST"])
@admin_required
def set_days(client_id):
    try:
        remaining_days = int(request.form.get("remaining_days", "0"))
        if remaining_days < 0:
            raise ValueError
    except ValueError:
        flash("Days left 0 ya usse zyada hone chahiye.")
        return redirect(url_for("dashboard"))

    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (client_id,)
    ).fetchone()

    if not client:
        connection.close()
        abort(404)

    new_expiry = now_utc() + timedelta(days=remaining_days)

    connection.execute(
        """
        UPDATE clients
        SET valid_until = ?, plan_days = ?
        WHERE id = ?
        """,
        (new_expiry.isoformat(), remaining_days, client_id),
    )
    connection.commit()
    connection.close()
    log_client_activity(client_id, "Validity Changed", f"Remaining days set to {remaining_days}")

    flash(f"Client ke remaining days {remaining_days} set kar diye gaye.")
    return redirect(url_for("dashboard"))


@app.route("/admin/toggle-client/<int:client_id>", methods=["POST"])
@admin_required
def toggle_client(client_id):
    connection = get_db()
    client = connection.execute(
        "SELECT is_active FROM clients WHERE id = ?", (client_id,)
    ).fetchone()

    if not client:
        connection.close()
        abort(404)

    new_status = 0 if client["is_active"] else 1
    connection.execute(
        "UPDATE clients SET is_active = ? WHERE id = ?",
        (new_status, client_id)
    )
    connection.commit()
    connection.close()

    return redirect(url_for("dashboard"))


@app.route("/admin/delete-client/<int:client_id>", methods=["POST"])
@admin_required
def delete_client(client_id):
    connection = get_db()
    connection.execute("DELETE FROM clients WHERE id = ?", (client_id,))
    connection.commit()
    connection.close()
    flash("Client delete ho gaya.")
    return redirect(url_for("dashboard"))


@app.route("/r/avc")
def demo_review_page():
    return render_template("demo-review.html")


@app.route("/r/<company_slug>")
def client_page(company_slug):
    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE company_slug = ?",
        (company_slug,)
    ).fetchone()
    connection.close()

    # Manual inactive ya plan expired hone par public page block rahega.
    if not client or client_status(client) != "Active":
        abort(404)

    return render_template("client-page.html", client=client)


@app.route("/admin/qr/<int:client_id>")
def download_qr(client_id):
    is_admin = session.get("admin_logged_in")
    is_owner = (
        session.get("client_logged_in")
        and session.get("client_id") == client_id
    )

    if not is_admin and not is_owner:
        return redirect(url_for("client_login"))

    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (client_id,)
    ).fetchone()
    connection.close()

    if not client:
        abort(404)

    if not is_admin and client_status(client) != "Active":
        flash("Plan inactive hai. QR code abhi available nahi hai.")
        return redirect(url_for("client_dashboard"))

    review_page_url = url_for(
        "client_page",
        company_slug=client["company_slug"],
        _external=True
    )

    # ============================================================
    # BRANDED QR POSTER
    # ============================================================
    # Fixed poster layout: the design is generated here for every client.
    # The QR encodes only the client's WebOM review-page URL; that URL is
    # never printed as text on the poster.
    poster_width = 1200
    poster_height = 1600
    margin = 28

    poster = Image.new("RGB", (poster_width, poster_height), "white")
    draw = ImageDraw.Draw(poster)

    def load_font(size, bold=False):
        # WebOM ships its own TrueType fonts so poster text renders identically
        # on localhost and production/VPS. Never fall back to Pillow's tiny
        # bitmap default font for the poster.
        bundled = BASE_DIR / "static" / "fonts" / (
            "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        )
        if not bundled.exists():
            raise RuntimeError(
                f"WebOM poster font is missing: {bundled}"
            )
        return ImageFont.truetype(str(bundled), size)

    def bbox(text, font):
        return draw.textbbox((0, 0), text, font=font)

    def centered(text, y, font, fill):
        box = bbox(text, font)
        x = (poster_width - (box[2] - box[0])) // 2
        draw.text((x, y), text, font=font, fill=fill)

    def fit_font(text, max_width, size, min_size=28, bold=True):
        while size > min_size:
            font = load_font(size, bold)
            if bbox(text, font)[2] - bbox(text, font)[0] <= max_width:
                return font
            size -= 2
        return load_font(min_size, bold)

    # ---- Color side bands, matching the supplied reference style. ----
    top_h = 205
    draw.polygon([(margin, margin), (poster_width - margin, margin),
                  (poster_width - margin, 250), (poster_width // 2, 78),
                  (margin, 250)], fill="white")
    draw.polygon([(margin, margin), (poster_width // 2, 78),
                  (margin, 250)], fill="#e1261c")
    draw.polygon([(poster_width // 2, 78), (poster_width - margin, margin),
                  (poster_width - margin, 250)], fill="#ffad00")

    bottom_y = poster_height - 210
    draw.polygon([(margin, bottom_y), (poster_width - margin, poster_height - margin),
                  (margin, poster_height - margin)], fill="#078b49")
    draw.polygon([(poster_width // 3, poster_height - margin),
                  (poster_width - margin, bottom_y),
                  (poster_width - margin, poster_height - margin)], fill="#0865e8")

    # Thin black outer frame.
    draw.rectangle((margin, margin, poster_width - margin, poster_height - margin),
                   outline="black", width=5)

    # ---- Client branding ----
    logo_drawn = False
    logo_url = (client["logo_url"] or "").strip()
    if logo_url:
        try:
            req = Request(logo_url, headers={"User-Agent": "Mozilla/5.0 WebOM-AI"})
            with urlopen(req, timeout=10) as response:
                logo = Image.open(io.BytesIO(response.read())).convert("RGBA")

            alpha = logo.getchannel("A")
            abox = alpha.getbbox()
            if abox:
                logo = logo.crop(abox)

            # Remove white canvas around logos so the real mark stays large.
            white_bg = Image.new("RGB", logo.size, "white")
            white_bg.paste(logo, (0, 0), logo)
            diff = ImageChops.difference(white_bg, Image.new("RGB", logo.size, "white"))
            wbox = diff.getbbox()
            if wbox:
                logo = logo.crop(wbox)

            max_w, max_h = 620, 230
            scale = min(max_w / logo.width, max_h / logo.height, 1.0)
            logo = logo.resize((max(1, int(logo.width * scale)),
                                max(1, int(logo.height * scale))), Image.Resampling.LANCZOS)
            lx = (poster_width - logo.width) // 2
            ly = 105
            poster.paste(logo, (lx, ly), logo)
            logo_drawn = True
        except Exception as error:
            print(f"QR poster logo could not be loaded for client {client_id}: {error}")

    company_name = (client["company_name"] or "Your Business").strip()
    if not logo_drawn:
        company_font = fit_font(company_name, poster_width - 160, 68, 32, True)
        centered(company_name, 118, company_font, "#172b4d")

    # Small divider under the branding.
    draw.rectangle((poster_width // 2 - 80, 300, poster_width // 2 + 80, 306), fill="#09b6ed")

    # ---- Google review section ----
    centered("REVIEW US ON", 340, load_font(52, True), "#111111")

    google_font = load_font(120, False)
    google = [("G", "#4285F4"), ("o", "#DB4437"), ("o", "#F4B400"),
              ("g", "#4285F4"), ("l", "#0F9D58"), ("e", "#DB4437")]
    widths = [bbox(ch, google_font)[2] - bbox(ch, google_font)[0] for ch, _ in google]
    total = sum(widths)
    gx = (poster_width - total) // 2
    for (ch, color), w in zip(google, widths):
        draw.text((gx, 405), ch, font=google_font, fill=color)
        gx += w

    rating_font = load_font(42, True)
    star_font = load_font(43, False)
    rating = "5.0"
    stars = "★ ★ ★ ★ ★"
    rw = bbox(rating, rating_font)[2] - bbox(rating, rating_font)[0]
    sw = bbox(stars, star_font)[2] - bbox(stars, star_font)[0]
    rx = (poster_width - rw - 28 - sw) // 2
    draw.text((rx, 535), rating, font=rating_font, fill="#17233d")
    draw.text((rx + rw + 28, 532), stars, font=star_font, fill="#F4B400")

    # ---- QR with colored Google-style corner brackets ----
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=16,
        border=4,
    )
    qr.add_data(review_page_url)
    qr.make(fit=True)
    qr_image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    qr_size = 610
    qr_image = qr_image.resize((qr_size, qr_size), Image.Resampling.NEAREST)
    qx = (poster_width - qr_size) // 2
    qy = 625
    poster.paste(qr_image, (qx, qy))

    # Four open corner brackets outside the QR. They do not overlap the code.
    bracket = 95
    stroke = 13
    gap = 16
    red, orange, green, blue = "#ff1717", "#ff9d00", "#0a9f55", "#126be8"
    # top-left
    draw.line([(qx-gap, qy+bracket), (qx-gap, qy-gap), (qx+bracket, qy-gap)], fill=red, width=stroke)
    # top-right
    draw.line([(qx+qr_size-bracket, qy-gap), (qx+qr_size+gap, qy-gap), (qx+qr_size+gap, qy+bracket)], fill=orange, width=stroke)
    # bottom-left
    draw.line([(qx-gap, qy+qr_size-bracket), (qx-gap, qy+qr_size+gap), (qx+bracket, qy+qr_size+gap)], fill=green, width=stroke)
    # bottom-right
    draw.line([(qx+qr_size-bracket, qy+qr_size+gap), (qx+qr_size+gap, qy+qr_size+gap), (qx+qr_size+gap, qy+qr_size-bracket)], fill=blue, width=stroke)

    # ---- Footer: only WebOM AI ----
    footer_font = load_font(32, True)
    centered("WebOM AI", poster_height - 105, footer_font, "white")

    # Save the completed poster into memory before sending it to the browser.
    image_bytes = io.BytesIO()
    poster.save(image_bytes, format="PNG", optimize=True)
    image_bytes.seek(0)

    return send_file(
        image_bytes,
        mimetype="image/png",
        as_attachment=True,
        download_name=f"{client['company_slug']}-qr-poster.png",
    )


@app.route("/generate-review", methods=["POST"])
def generate_review():
    data = request.get_json(silent=True) or {}

    client_id = data.get("client_id")
    company_name = data.get("company_name", "").strip()
    service = data.get("service", "").strip()
    staff = data.get("staff", "").strip()
    service_quality = data.get("service_quality", "").strip()
    recommend = data.get("recommend", "").strip()

    # The public /r/avc demo intentionally does not have a real client_id.
    # Demo requests are tracked with client_id = NULL and shown separately
    # in Admin -> API Usage.
    is_demo = client_id in (None, "", 0, "0")

    if not company_name:
        return {"error": "Company name is required."}, 400

    if not service and not staff and not service_quality and not recommend:
        return {"error": "Please select at least one option or enter the service you used."}, 400

    client = None

    if not is_demo:
        try:
            client_id = int(client_id)
        except (TypeError, ValueError):
            return {"error": "Invalid client information."}, 400

        connection = get_db()
        client = connection.execute(
            "SELECT * FROM clients WHERE id = ?",
            (client_id,)
        ).fetchone()
        connection.close()

        if not client:
            return {"error": "Client not found."}, 404

        if client_status(client) != "Active":
            return {"error": "This review service is currently inactive."}, 403

    sync_api_pools()

    if is_demo:
        # Demo uses the active API pool order directly and falls back through
        # the remaining active pools. No client assignment is created.
        active_pools = get_active_api_pools()

        if not active_pools:
            return {
                "error": "No AI API is configured. Add an AI API key in .env."
            }, 500

        pool_ids = [pool["id"] for pool in active_pools]
        pool_map = {pool["id"]: pool for pool in active_pools}
    else:
        assignment = assign_api_to_client(client_id)

        if not assignment:
            return {
                "error": "No AI API is configured. Add an AI API key in .env."
            }, 500

        # Always try this client's primary first, then its assigned backup.
        pool_ids = [assignment["primary_pool_id"]]

        if assignment["backup_pool_id"]:
            pool_ids.append(assignment["backup_pool_id"])

        connection = get_db()
        placeholders = ",".join("?" for _ in pool_ids)
        pools = connection.execute(
            f"""
            SELECT *
            FROM api_pools
            WHERE id IN ({placeholders})
            """,
            pool_ids
        ).fetchall()
        connection.close()

        pool_map = {pool["id"]: pool for pool in pools}

    business_service = (
        (client["business_service"] or "").strip()
        if client and "business_service" in client.keys()
        else ""
    )

    prompt = f"""
You write genuine customer review suggestions based only on the customer feedback provided below.

Company: {company_name}
Business service: {business_service or "Not provided"}
Service / product used: {service or "Not provided"}
Staff professionalism: {staff or "Not provided"}
Service quality: {service_quality or "Not provided"}
Overall satisfaction: {recommend or "Not provided"}

Create exactly 3 different review suggestions in this exact language order:
1. English
2. English
3. Hindi in Devanagari script (हिन्दी)

Rules:
- Write only valid JSON.
- Return exactly this format:
["English review 1", "English review 2", "हिंदी review 3"]
- Review 1 must be natural, simple English.
- Review 2 must be natural, simple English and different from Review 1.
- Review 3 MUST be natural Hindi written in Devanagari script. Do not write Roman Hindi/Hinglish for Review 3.
- Review 3 may keep necessary business names or common brand/service names in their original form, but the sentence itself must be Hindi.
- Each review should be 2 to 4 sentences.
- Do not invent specific events, prices, names, dates, or promises.
- Do not make all reviews sound the same.
- Do not include markdown, labels, numbering, or explanations inside the reviews.
- If a service / product is provided, naturally make the reviews relevant to that service / product.
- Do not force the service / product name into every review.
- Use only the information provided.
"""

    for pool_id in pool_ids:
        pool = pool_map.get(pool_id)

        if not pool:
            continue

        try:
            # Count every provider request attempt. For demo requests client_id
            # remains NULL so the Admin page can show DEMO separately.
            record_api_request(
                pool_id,
                None if is_demo else client_id
            )

            content = call_ai_pool(pool, prompt)
            reviews = parse_review_response(content)

            # The product requirement is fixed: 2 English suggestions +
            # 1 Hindi suggestion. Validate the language mix before accepting
            # a provider response. If a provider ignores the instruction,
            # treat that provider attempt as failed and use the assigned
            # fallback API instead.
            if not review_language_mix_is_valid(reviews):
                raise ValueError(
                    "AI returned an invalid language mix. Expected 2 English reviews and 1 Hindi review."
                )

            return {"reviews": reviews}

        except Exception as error:
            print(
                f"AI API failed: {pool['name']} "
                f"({pool['provider']}): {error}"
            )
            # Primary failed -> automatically try the next available API.
            continue

    return {
        "error": "Review suggestions could not be generated right now. Please try again."
    }, 503


init_db()
sync_api_pools()
ensure_all_client_assignments()

if __name__ == "__main__":
    app.run(debug=False)
