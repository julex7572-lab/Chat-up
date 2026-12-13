
import os
import re
import secrets
import hashlib
from datetime import datetime

from flask import (
    Blueprint, current_app, render_template, request,
    redirect, url_for, session, flash, send_from_directory,
    abort, make_response
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from database import get_db


settings_bp = Blueprint("settings", __name__)

WALLPAPER_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
DEVICE_COOKIE = "chatup_device_key"


# =====================================================
# DATABASE SETUP
# =====================================================

def init_settings_tables():
    db = get_db()

    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                wallpaper_filename TEXT,
                enter_to_send INTEGER NOT NULL DEFAULT 0,
                message_notifications INTEGER NOT NULL DEFAULT 1,
                call_notifications INTEGER NOT NULL DEFAULT 1,
                notification_preview INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS saved_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_hash TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(device_hash, user_id),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        db.commit()

    except Exception:
        db.rollback()
        current_app.logger.exception("Settings database setup failed")
        raise
    finally:
        db.close()


@settings_bp.record_once
def setup_settings(state):
    init_settings_tables()


# =====================================================
# HELPERS
# =====================================================

def logged_in():
    return "user_id" in session


def settings_defaults():
    return {
        "wallpaper_filename": None,
        "enter_to_send": 0,
        "message_notifications": 1,
        "call_notifications": 1,
        "notification_preview": 1
    }


def get_user_settings(user_id):
    db = get_db()

    try:
        db.execute("""
            INSERT OR IGNORE INTO user_settings (user_id)
            VALUES (?)
        """, (user_id,))
        db.commit()

        row = db.execute("""
            SELECT * FROM user_settings WHERE user_id = ?
        """, (user_id,)).fetchone()

        return dict(row) if row else settings_defaults()

    finally:
        db.close()


def get_device_hash():
    raw_key = request.cookies.get(DEVICE_COOKIE)

    if not raw_key:
        return None

    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def wallpaper_folder():
    folder = os.path.join(
        current_app.instance_path,
        "uploads",
        "wallpapers"
    )
    os.makedirs(folder, exist_ok=True)
    return folder


def delete_wallpaper(filename):
    if not filename:
        return

    path = os.path.join(wallpaper_folder(), filename)

    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            current_app.logger.exception("Could not delete wallpaper")


def get_saved_accounts():
    device_hash = get_device_hash()

    if not device_hash:
        return []

    db = get_db()

    try:
        return db.execute("""
            SELECT
                saved_accounts.id,
                saved_accounts.user_id,
                saved_accounts.created_at,
                users.username,
                users.display_name,
                users.profile_picture
            FROM saved_accounts
            JOIN users ON users.id = saved_accounts.user_id
            WHERE saved_accounts.device_hash = ?
            ORDER BY saved_accounts.id DESC
        """, (device_hash,)).fetchall()

    finally:
        db.close()


@settings_bp.app_context_processor
def inject_settings():
    if not logged_in():
        return {"settings": settings_defaults()}

    try:
        return {
            "settings": get_user_settings(session["user_id"])
        }
    except Exception:
        current_app.logger.exception("Could not load user settings")
        return {"settings": settings_defaults()}


# =====================================================
# SETTINGS HOME
# =====================================================

@settings_bp.route("/settings")
def settings_home():
    if not logged_in():
        return redirect(url_for("login"))

    db = get_db()

    try:
        user = db.execute("""
            SELECT id, username, email, display_name, profile_picture
            FROM users
            WHERE id = ?
        """, (session["user_id"],)).fetchone()
    finally:
        db.close()

    if not user:
        session.clear()
        return redirect(url_for("login"))

    return render_template(
        "settings.html",
        user=user,
        settings=get_user_settings(session["user_id"]),
        saved_accounts=get_saved_accounts()
    )


# =====================================================
# HELP & ABOUT
# =====================================================

@settings_bp.route("/settings/help")
def help_about():
    if not logged_in():
        return redirect(url_for("login"))

    return render_template("help_about.html")


# =====================================================
# CHAT AND NOTIFICATION PREFERENCES
# =====================================================

@settings_bp.route("/settings/preferences", methods=["POST"])
def update_preferences():
    if not logged_in():
        return redirect(url_for("login"))

    enter_to_send = int(
        request.form.get("enter_to_send") == "on"
    )

    message_notifications = int(
        request.form.get("message_notifications") == "on"
    )

    call_notifications = int(
        request.form.get("call_notifications") == "on"
    )

    notification_preview = int(
        request.form.get("notification_preview") == "on"
    )

    db = get_db()

    try:
        db.execute("""
            INSERT OR IGNORE INTO user_settings (user_id)
            VALUES (?)
        """, (session["user_id"],))

        db.execute("""
            UPDATE user_settings
            SET enter_to_send = ?,
                message_notifications = ?,
                call_notifications = ?,
                notification_preview = ?
            WHERE user_id = ?
        """, (
            enter_to_send,
            message_notifications,
            call_notifications,
            notification_preview,
            session["user_id"]
        ))

        db.commit()
        flash("Your preferences have been saved.")

    except Exception:
        db.rollback()
        current_app.logger.exception("Preference update failed")
        flash("Could not save your preferences.")

    finally:
        db.close()

    return redirect(url_for("settings.settings_home"))


# =====================================================
# CHANGE PASSWORD
# =====================================================

@settings_bp.route("/settings/password", methods=["POST"])
def change_password():
    if not logged_in():
        return redirect(url_for("login"))

    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")

    db = get_db()

    try:
        user = db.execute("""
            SELECT password FROM users WHERE id = ?
        """, (session["user_id"],)).fetchone()

        if not user:
            session.clear()
            return redirect(url_for("login"))

        if not check_password_hash(user["password"], current_password):
            flash("Your current password is incorrect.")
            return redirect(url_for("settings.settings_home"))

        if len(new_password) < 8:
            flash("Your new password must contain at least 8 characters.")
            return redirect(url_for("settings.settings_home"))

        if new_password != confirm_password:
            flash("The new passwords do not match.")
            return redirect(url_for("settings.settings_home"))

        db.execute("""
            UPDATE users
            SET password = ?
            WHERE id = ?
        """, (
            generate_password_hash(new_password),
            session["user_id"]
        ))

        db.commit()
        flash("Your password has been changed.")

    except Exception:
        db.rollback()
        current_app.logger.exception("Password update failed")
        flash("Could not change your password.")

    finally:
        db.close()

    return redirect(url_for("settings.settings_home"))


# =====================================================
# CHANGE CHAT WALLPAPER
# =====================================================

@settings_bp.route("/settings/wallpaper", methods=["POST"])
def upload_wallpaper():
    if not logged_in():
        return redirect(url_for("login"))

    upload = request.files.get("wallpaper")

    if not upload or not upload.filename:
        flash("Choose a wallpaper image first.")
        return redirect(url_for("settings.settings_home"))

    original = secure_filename(upload.filename)

    if not original:
        flash("Invalid filename.")
        return redirect(url_for("settings.settings_home"))

    extension = os.path.splitext(original)[1].lower().lstrip(".")

    if extension not in WALLPAPER_EXTENSIONS:
        flash("Wallpaper must be JPG, JPEG, PNG or WEBP.")
        return redirect(url_for("settings.settings_home"))

    folder = wallpaper_folder()

    filename = (
        str(session["user_id"]) + "_" +
        secrets.token_hex(16) + "." + extension
    )

    path = os.path.join(folder, filename)

    try:
        upload.save(path)

        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            if os.path.exists(path):
                os.remove(path)

            flash("The uploaded wallpaper is empty.")
            return redirect(url_for("settings.settings_home"))

        db = get_db()

        try:
            db.execute("""
                INSERT OR IGNORE INTO user_settings (user_id)
                VALUES (?)
            """, (session["user_id"],))

            old = db.execute("""
                SELECT wallpaper_filename
                FROM user_settings
                WHERE user_id = ?
            """, (session["user_id"],)).fetchone()

            old_filename = old["wallpaper_filename"] if old else None

            db.execute("""
                UPDATE user_settings
                SET wallpaper_filename = ?
                WHERE user_id = ?
            """, (filename, session["user_id"]))

            db.commit()

            if old_filename and old_filename != filename:
                delete_wallpaper(old_filename)

            flash("Chat wallpaper updated.")

        except Exception:
            db.rollback()
            if os.path.exists(path):
                os.remove(path)

            current_app.logger.exception("Wallpaper database update failed")
            flash("Could not save your wallpaper.")

        finally:
            db.close()

    except Exception:
        current_app.logger.exception("Wallpaper upload failed")
        if os.path.exists(path):
            os.remove(path)

        flash("Could not upload wallpaper.")

    return redirect(url_for("settings.settings_home"))


# =====================================================
# REMOVE WALLPAPER
# =====================================================

@settings_bp.route("/settings/wallpaper/remove", methods=["POST"])
def remove_wallpaper():
    if not logged_in():
        return redirect(url_for("login"))

    db = get_db()
    old_filename = None

    try:
        row = db.execute("""
            SELECT wallpaper_filename
            FROM user_settings
            WHERE user_id = ?
        """, (session["user_id"],)).fetchone()

        if row:
            old_filename = row["wallpaper_filename"]

        db.execute("""
            UPDATE user_settings
            SET wallpaper_filename = NULL
            WHERE user_id = ?
        """, (session["user_id"],))

        db.commit()

        delete_wallpaper(old_filename)
        flash("Chat wallpaper removed.")

    except Exception:
        db.rollback()
        current_app.logger.exception("Wallpaper removal failed")
        flash("Could not remove wallpaper.")

    finally:
        db.close()

    return redirect(url_for("settings.settings_home"))


# =====================================================
# SECURE WALLPAPER VIEW
# =====================================================

@settings_bp.route("/settings/wallpaper/<filename>")
def view_wallpaper(filename):
    if not logged_in():
        return redirect(url_for("login"))

    db = get_db()

    try:
        row = db.execute("""
            SELECT wallpaper_filename
            FROM user_settings
            WHERE user_id = ?
        """, (session["user_id"],)).fetchone()

        if not row or row["wallpaper_filename"] != filename:
            abort(404)

    finally:
        db.close()

    response = send_from_directory(wallpaper_folder(), filename)
    response.headers["Cache-Control"] = "private, no-store"
    return response


# =====================================================
# SAVE CURRENT ACCOUNT ON THIS DEVICE
# =====================================================

@settings_bp.route("/settings/accounts/save", methods=["POST"])
def save_current_account():
    if not logged_in():
        return redirect(url_for("login"))

    password = request.form.get("password", "")

    db = get_db()

    try:
        user = db.execute("""
            SELECT password FROM users WHERE id = ?
        """, (session["user_id"],)).fetchone()

        if not user or not check_password_hash(user["password"], password):
            flash("Password is incorrect. Account was not saved.")
            return redirect(url_for("settings.settings_home"))

    finally:
        db.close()

    raw_key = request.cookies.get(DEVICE_COOKIE)

    if not raw_key:
        raw_key = secrets.token_urlsafe(32)

    device_hash = hashlib.sha256(
        raw_key.encode("utf-8")
    ).hexdigest()

    db = get_db()

    try:
        db.execute("""
            INSERT OR IGNORE INTO saved_accounts
            (device_hash, user_id)
            VALUES (?, ?)
        """, (device_hash, session["user_id"]))

        db.commit()
        flash("This account has been saved on this device.")

    except Exception:
        db.rollback()
        current_app.logger.exception("Save account failed")
        flash("Could not save this account.")

    finally:
        db.close()

    response = make_response(
        redirect(url_for("settings.settings_home"))
    )

    response.set_cookie(
        DEVICE_COOKIE,
        raw_key,
        max_age=60 * 60 * 24 * 365,
        httponly=True,
        secure=bool(os.environ.get("RENDER")),
        samesite="Lax"
    )

    return response


# =====================================================
# SWITCH SAVED ACCOUNT
# =====================================================

@settings_bp.route(
    "/settings/accounts/switch/<int:account_id>",
    methods=["POST"]
)
def switch_saved_account(account_id):
    device_hash = get_device_hash()

    if not device_hash:
        flash("No saved accounts were found on this device.")
        return redirect(url_for("settings.settings_home"))

    db = get_db()

    try:
        account = db.execute("""
            SELECT users.id, users.username
            FROM saved_accounts
            JOIN users ON users.id = saved_accounts.user_id
            WHERE saved_accounts.id = ?
            AND saved_accounts.device_hash = ?
        """, (account_id, device_hash)).fetchone()

        if not account:
            flash("This saved account is unavailable.")
            return redirect(url_for("settings.settings_home"))

        session.clear()
        session["user_id"] = account["id"]
        session["username"] = account["username"]

        flash("Account switched.")

    finally:
        db.close()

    return redirect(url_for("home"))


# =====================================================
# REMOVE SAVED ACCOUNT
# =====================================================

@settings_bp.route(
    "/settings/accounts/remove/<int:account_id>",
    methods=["POST"]
)
def remove_saved_account(account_id):
    device_hash = get_device_hash()

    if not device_hash:
        flash("No saved accounts were found on this device.")
        return redirect(url_for("settings.settings_home"))

    db = get_db()

    try:
        db.execute("""
            DELETE FROM saved_accounts
            WHERE id = ? AND device_hash = ?
        """, (account_id, device_hash))

        db.commit()
        flash("Saved account removed from this device.")

    except Exception:
        db.rollback()
        current_app.logger.exception("Remove saved account failed")
        flash("Could not remove the saved account.")

    finally:
        db.close()

    return redirect(url_for("settings.settings_home"))
