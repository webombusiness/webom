import json
import os
import io
import sqlite3
import secrets
import string
import re
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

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


def init_db():
    connection = get_db()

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
            logo_url TEXT,
            google_review_url TEXT NOT NULL,
            client_phone TEXT,
            payment_status TEXT DEFAULT 'Pending',
            last_payment_amount INTEGER,
            last_payment_date TEXT,
            client_email TEXT,
            client_password_hash TEXT,
            plan_days INTEGER DEFAULT 30,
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
            "ALTER TABLE clients ADD COLUMN plan_days INTEGER DEFAULT 30"
        )
    if "valid_until" not in columns:
        connection.execute(
            "ALTER TABLE clients ADD COLUMN valid_until TEXT"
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
        plan_days = int(old_client["plan_days"] or 30)
        expiry = now_utc() + timedelta(days=plan_days)
        connection.execute(
            "UPDATE clients SET valid_until = ? WHERE id = ?",
            (expiry.isoformat(), old_client["id"]),
        )

    connection.commit()
    connection.close()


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
    return render_template("index.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if (
            secrets.compare_digest(username, ADMIN_USERNAME)
            and check_password_hash(ADMIN_PASSWORD_HASH, password)
        ):
            session.clear()
            session["admin_logged_in"] = True
            return redirect(url_for("dashboard"))

        flash("Invalid username or password.")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/client-login", methods=["GET", "POST"])
def client_login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        connection = get_db()
        client = connection.execute(
            "SELECT * FROM clients WHERE lower(client_email) = ?",
            (email,)
        ).fetchone()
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

        flash("Email ya password galat hai.")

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

    whatsapp_number = os.getenv("WHATSAPP_NUMBER", "919999999999").strip().replace("+", "").replace(" ", "").replace("-", "")
    whatsapp_message = (
        "Hello Webom AI, I want to extend my subscription.\n\n"
        f"Client ID: {client['client_code']}\n"
        f"Business Name: {client['company_name']}\n"
        f"Email: {client['client_email']}\n"
        f"Current Plan: {client['plan_days'] or 0} days\n"
        f"Current Valid Until: {client['valid_until'] or 'Not set'}\n"
        f"Days Remaining: {days_left(client) if days_left(client) is not None else 0}\n\n"
        "Please extend my subscription. I will coordinate the payment and renewal with you on WhatsApp."
    )
    from urllib.parse import quote
    whatsapp_extend_url = f"https://wa.me/{whatsapp_number}?text={quote(whatsapp_message)}"

    return render_template(
        "client-dashboard.html",
        client=client,
        review_page_url=review_page_url,
        whatsapp_extend_url=whatsapp_extend_url,
        status=client_status(client),
        days_remaining=days_left(client),
        expired=is_plan_expired(client),
    )


@app.route("/admin")
@admin_required
def dashboard():
    sync_expired_payments()
    connection = get_db()
    clients = connection.execute(
        "SELECT * FROM clients ORDER BY id DESC"
    ).fetchall()
    connection.close()

    total_clients = len(clients)
    active_clients = sum(1 for c in clients if client_status(c) == "Active")
    expired_clients = total_clients - active_clients
    pending_payments = sum(1 for c in clients if (c["payment_status"] or "Pending") != "Paid")
    total_revenue = sum((c["last_payment_amount"] or 0) for c in clients if (c["payment_status"] or "") == "Paid")
    expiring_soon = sum(
        1 for c in clients
        if client_status(c) == "Active"
        and days_left(c) is not None
        and days_left(c) <= 7
    )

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
    )


@app.route("/admin/add-client", methods=["GET", "POST"])
@admin_required
def add_client():
    suggested_client_code = next_client_code()

    if request.method == "POST":
        # Auto-generated ID is shown to the admin but remains editable.
        client_code = request.form.get("client_code", "").strip().upper() or suggested_client_code
        company_name = request.form.get("company_name", "").strip()
        company_slug = make_company_slug(company_name, client_code)
        google_review_url = request.form.get("google_review_url", "").strip()
        client_phone = request.form.get("client_phone", "").strip()
        logo_url = request.form.get("logo_url", "").strip()
        client_email = request.form.get("client_email", "").strip().lower()
        client_password = request.form.get("client_password", "")
        plan_days_text = request.form.get("plan_days", "30").strip()

        if not client_code or not company_name or not google_review_url:
            flash("Client ID, company name and Google Review link are required.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if not re.fullmatch(r"WEB-\d{4,}", client_code):
            flash("Client ID must use the format WEB-0001. You can change the number as needed.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if client_phone and not re.fullmatch(r"\+?[0-9 ()-]{8,20}", client_phone):
            flash("Enter a valid client mobile number.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if not client_email or not client_password:
            flash("Client email and password are required.")
            return render_template("add-client.html", suggested_client_code=client_code)

        try:
            plan_days = int(plan_days_text)
            if plan_days < 1:
                raise ValueError
        except ValueError:
            flash("Plan validity must be at least 1 day.")
            return render_template("add-client.html", suggested_client_code=client_code)

        if len(client_password) < 6:
            flash("Client password must be at least 6 characters.")
            return render_template("add-client.html", suggested_client_code=client_code)

        valid_until = (now_utc() + timedelta(days=plan_days)).isoformat()

        connection = get_db()
        try:
            connection.execute(
                """
                INSERT INTO clients
                (client_code, company_name, company_slug, logo_url, google_review_url,
                 client_phone, payment_status, last_payment_amount, last_payment_date, client_email, client_password_hash, plan_days, valid_until)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    client_code,
                    company_name,
                    company_slug,
                    logo_url,
                    google_review_url,
                    client_phone,
                    'Pending',
                    None,
                    None,
                    client_email,
                    generate_password_hash(client_password),
                    plan_days,
                    valid_until,
                ),
            )
            connection.commit()
            flash("Client created successfully.")
            return redirect(url_for("dashboard"))
        except sqlite3.IntegrityError:
            flash("This Client ID or client email is already in use.")
        finally:
            connection.close()

        return render_template("add-client.html", suggested_client_code=client_code)

    return render_template("add-client.html", suggested_client_code=suggested_client_code)


@app.route("/admin/edit-client/<int:client_id>", methods=["GET", "POST"])
@admin_required
def edit_client(client_id):
    connection = get_db()
    client = connection.execute(
        "SELECT * FROM clients WHERE id = ?", (client_id,)
    ).fetchone()

    if not client:
        connection.close()
        abort(404)

    if request.method == "POST":
        client_code = request.form.get("client_code", "").strip().upper()
        company_name = request.form.get("company_name", "").strip()
        google_review_url = request.form.get("google_review_url", "").strip()
        client_phone = request.form.get("client_phone", "").strip()
        client_email = request.form.get("client_email", "").strip().lower()
        logo_url = request.form.get("logo_url", "").strip()

        if not client_code or not company_name or not google_review_url:
            connection.close()
            flash("Client ID, company name and Google Review link are required.")
            return render_template("edit-client.html", client=client)

        if not re.fullmatch(r"WEB-\d{4,}", client_code):
            connection.close()
            flash("Client ID must use the format WEB-0001.")
            return render_template("edit-client.html", client=client)

        if client_phone and not re.fullmatch(r"\+?[0-9 ()-]{8,20}", client_phone):
            connection.close()
            flash("Enter a valid client mobile number.")
            return render_template("edit-client.html", client=client)

        try:
            connection.execute(
                """
                UPDATE clients
                SET client_code = ?, company_name = ?, company_slug = ?,
                    google_review_url = ?, client_phone = ?, client_email = ?, logo_url = ?
                WHERE id = ?
                """,
                (
                    client_code,
                    company_name,
                    make_company_slug(company_name, client_code),
                    google_review_url,
                    client_phone,
                    client_email,
                    logo_url,
                    client_id,
                ),
            )
            connection.commit()
            flash("Client details updated successfully.")
            return redirect(url_for("dashboard"))
        except sqlite3.IntegrityError:
            flash("This Client ID or client email is already in use.")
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

    qr_image = qrcode.make(review_page_url)
    image_bytes = io.BytesIO()
    qr_image.save(image_bytes, format="PNG")
    image_bytes.seek(0)

    return send_file(
        image_bytes,
        mimetype="image/png",
        as_attachment=True,
        download_name=f"{client['company_slug']}-qr.png",
    )


@app.route("/generate-review", methods=["POST"])
def generate_review():
    data = request.get_json(silent=True) or {}

    company_name = data.get("company_name", "").strip()
    service = data.get("service", "").strip()
    staff = data.get("staff", "").strip()
    recommend = data.get("recommend", "").strip()

    if not company_name:
        return {"error": "Company name is required."}, 400

    if not service and not staff and not recommend:
        return {"error": "Please select at least one option."}, 400

    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        return {"error": "AI service is not configured."}, 500

    try:
        from groq import Groq
        client = Groq(api_key=api_key)

        prompt = f"""
You write genuine customer review suggestions in natural English.

Company: {company_name}
Service experience: {service or "Not provided"}
Staff experience: {staff or "Not provided"}
Recommendation: {recommend or "Not provided"}

Create exactly 3 different review suggestions.

Rules:
- Write only valid JSON.
- Return exactly this format:
["review 1", "review 2", "review 3"]
- Each review should be 2 to 4 sentences.
- Use natural, simple English.
- Do not invent specific events, prices, names, dates, or promises.
- Do not make all reviews sound the same.
- Do not include markdown or explanations.
- Use only the information provided.
"""

        response = client.chat.completions.create(
            model="openai/gpt-oss-20b",
            messages=[
                {
                    "role": "system",
                    "content": "You generate honest and natural review suggestions."
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.8,
            max_tokens=500,
        )

        reviews = json.loads(response.choices[0].message.content.strip())

        if not isinstance(reviews, list) or len(reviews) != 3:
            raise ValueError("AI did not return exactly 3 reviews.")

        reviews = [
            review.strip()
            for review in reviews
            if isinstance(review, str) and review.strip()
        ]

        if len(reviews) != 3:
            raise ValueError("Invalid review format.")

        return {"reviews": reviews}

    except Exception as error:
        print("AI generation error:", error)
        return {
            "error": "Review suggestions could not be generated. Please try again."
        }, 500


init_db()

if __name__ == "__main__":
    app.run(debug=False)
