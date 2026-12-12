
import os
import hashlib
import secrets

from flask import (
    Blueprint, current_app, render_template, request,
    redirect, url_for, session, flash, send_from_directory,
    make_response, abort
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from database import get_db


settings_bp = Blueprint("settings", __name__)

DEVICE_COOKIE = "chatup_device_key"
WALLPAPER_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}


def logged_in():
    return bool(session.get("user_id"))


def settings_defaults():
    return {
        "wallpaper_filename": None,
        "enter_to_send": 0,
        "message_notifications": 1,
        "call_notifications": 1,
        "notification_preview": 1,
    }


def ensure_settings_tables():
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

        columns = {
            row["name"]
            for row in db.execute(
                "PRAGMA table_info(user_settings)"
            ).fetchall()
        }

        additions = {
            "wallpaper_filename": "TEXT",
            "enter_to_send": "INTEGER NOT NULL DEFAULT 0",
            "message_notifications": "INTEGER NOT NULL DEFAULT 1",
            "call_notifications": "INTEGER NOT NULL DEFAULT 1",
            "notification_preview": "INTEGER NOT NULL DEFAULT 1",
        }

        for column, definition in additions.items():
            if column not in columns:
                db.execute(
                    f"ALTER TABLE user_settings ADD COLUMN {column} {definition}"
                )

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
    finally:
        db.close()


@settings_bp.record_once
def setup_settings(state):
    ensure_settings_tables()


def get_settings(user_id):
    defaults = settings_defaults()
    db = get_db()
    try:
        row = db.execute(
            "SELECT * FROM user_settings WHERE user_id = ?",
            (user_id,)
        ).fetchone()

        if row:
            for key in defaults:
                defaults[key] = row[key]

        return defaults
    finally:
        db.close()


@settings_bp.app_context_processor
def inject_chatup_settings():
    if not session.get("user_id"):
        return {"settings": settings_defaults()}

    try:
        return {"settings": get_settings(session["user_id"])}
    except Exception:
        return {"settings": settings_defaults()}


def device_hash(raw_key):
    if not raw_key:
        return None
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def wallpaper_folder():
    folder = os.path.join(
        current_app.instance_path, "uploads", "wallpapers"
    )
    os.makedirs(folder, exist_ok=True)
    return folder


def get_user_wallpaper(user_id):
    db = get_db()
    try:
        row = db.execute(
            "SELECT wallpaper_filename FROM user_settings WHERE user_id = ?",
            (user_id,)
        ).fetchone()
        return row["wallpaper_filename"] if row else None
    finally:
        db.close()


@settings_bp.route("/settings")
def settings_home():
    if not logged_in():
        return redirect(url_for("login"))

    ensure_settings_tables()

    raw_key = request.cookies.get(DEVICE_COOKIE)
    new_cookie = not raw_key

    if not raw_key:
        raw_key = secrets.token_urlsafe(32)

    hashed_key = device_hash(raw_key)

    db = get_db()
    try:
        saved_accounts = db.execute("""
            SELECT users.id, users.username, users.display_name,
                   users.profile_picture
            FROM saved_accounts
            JOIN users ON users.id = saved_accounts.user_id
            WHERE saved_accounts.device_hash = ?
            ORDER BY saved_accounts.created_at DESC
        """, (hashed_key,)).fetchall()
    finally:
        db.close()

    response = make_response(render_template(
        "settings.html",
        saved_accounts=saved_accounts
    ))

    if new_cookie:
        response.set_cookie(
            DEVICE_COOKIE,
            raw_key,
            max_age=60 * 60 * 24 * 365,
            httponly=True,
            secure=bool(os.environ.get("RENDER")),
            samesite="Lax"
        )

    return response


@settings_bp.route("/settings/preferences", methods=["POST"])
def save_preferences():
    if not logged_in():
        return redirect(url_for("login"))

    user_id = session["user_id"]

    values = {
        "enter_to_send": int("enter_to_send" in request.form),
        "message_notifications": int("message_notifications" in request.form),
        "call_notifications": int("call_notifications" in request.form),
        "notification_preview": int("notification_preview" in request.form),
    }

    db = get_db()
    try:
        db.execute("""
            INSERT INTO user_settings (
                user_id, enter_to_send, message_notifications,
                call_notifications, notification_preview
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                enter_to_send = excluded.enter_to_send,
                message_notifications = excluded.message_notifications,
                call_notifications = excluded.call_notifications,
                notification_preview = excluded.notification_preview
        """, (
            user_id,
            values["enter_to_send"],
            values["message_notifications"],
            values["call_notifications"],
            values["notification_preview"],
        ))
        db.commit()
    finally:
        db.close()

    flash("Your preferences have been saved.", "success")
    return redirect(url_for("settings.settings_home"))


@settings_bp.route("/settings/password", methods=["POST"])
def change_password():
    if not logged_in():
        return redirect(url_for("login"))

    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")

    db = get_db()
    try:
        user = db.execute(
            "SELECT password FROM users WHERE id = ?",
            (session["user_id"],)
        ).fetchone()

        if not user or not check_password_hash(
            user["password"], current_password
        ):
            flash("Your current password is incorrect.", "error")
            return redirect(url_for("settings.settings_home"))

        if len(new_password) < 8:
            flash("Your new password must be at least 8 characters.", "error")
            return redirect(url_for("settings.settings_home"))

        if new_password != confirm_password:
            flash("The new passwords do not match.", "error")
            return redirect(url_for("settings.settings_home"))

        db.execute(
            "UPDATE users SET password = ? WHERE id = ?",
            (generate_password_hash(new_password), session["user_id"])
        )
        db.commit()
    finally:
        db.close()

    flash("Your password has been changed.", "success")
    return redirect(url_for("settings.settings_home"))


@settings_bp.route("/settings/wallpaper", methods=["POST"])
def upload_wallpaper():
    if not logged_in():
        return redirect(url_for("login"))

    file = request.files.get("wallpaper")

    if not file or not file.filename:
        flash("Choose an image first.", "error")
        return redirect(url_for("settings.settings_home"))

    filename = secure_filename(file.filename)
    if "." not in filename:
        flash("That image file is not supported.", "error")
        return redirect(url_for("settings.settings_home"))

    extension = filename.rsplit(".", 1)[1].lower()
    if extension not in WALLPAPER_EXTENSIONS:
        flash("Use JPG, PNG or WEBP images.", "error")
        return redirect(url_for("settings.settings_home"))

    user_id = session["user_id"]
    new_filename = f"user_{user_id}_{secrets.token_hex(12)}.{extension}"
    folder = wallpaper_folder()
    file.save(os.path.join(folder, new_filename))

    db = get_db()
    try:
        old_row = db.execute(
            "SELECT wallpaper_filename FROM user_settings WHERE user_id = ?",
            (user_id,)
        ).fetchone()

        old_filename = old_row["wallpaper_filename"] if old_row else None

        db.execute("""
            INSERT INTO user_settings (user_id, wallpaper_filename)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                wallpaper_filename = excluded.wallpaper_filename
        """, (user_id, new_filename))
        db.commit()
    finally:
        db.close()

    if old_filename and old_filename != new_filename:
        old_path = os.path.join(folder, old_filename)
        if os.path.isfile(old_path):
            os.remove(old_path)

    flash("Chat wallpaper updated.", "success")
    return redirect(url_for("settings.settings_home"))


@settings_bp.route("/settings/wallpaper/remove", methods=["POST"])
def remove_wallpaper():
    if not logged_in():
        return redirect(url_for("login"))

    user_id = session["user_id"]
    old_filename = get_user_wallpaper(user_id)

    db = get_db()
    try:
        db.execute("""
            INSERT INTO user_settings (user_id, wallpaper_filename)
            VALUES (?, NULL)
            ON CONFLICT(user_id) DO UPDATE SET
                wallpaper_filename = NULL
        """, (user_id,))
        db.commit()
    finally:
        db.close()

    if old_filename:
        path = os.path.join(wallpaper_folder(), old_filename)
        if os.path.isfile(path):
            os.remove(path)

    flash("Chat wallpaper removed.", "success")
    return redirect(url_for("settings.settings_home"))


@settings_bp.route("/settings/wallpaper/<filename>")
def serve_wallpaper(filename):
    if not logged_in():
        abort(403)

    expected = get_user_wallpaper(session["user_id"])
    if not expected or filename != expected:
        abort(404)

    return send_from_directory(wallpaper_folder(), filename)


@settings_bp.route("/settings/accounts/save", methods=["POST"])
def save_current_account():
    if not logged_in():
        return redirect(url_for("login"))

    password = request.form.get("password", "")
    user_id = session["user_id"]

    db = get_db()
    try:
        user = db.execute(
            "SELECT password FROM users WHERE id = ?",
            (user_id,)
        ).fetchone()

        if not user or not check_password_hash(user["password"], password):
            flash("Password confirmation failed. Account not saved.", "error")
            return redirect(url_for("settings.settings_home"))

        raw_key = request.cookies.get(DEVICE_COOKIE)
        new_cookie = not raw_key

        if not raw_key:
            raw_key = secrets.token_urlsafe(32)

        hashed_key = device_hash(raw_key)

        db.execute("""
            INSERT OR IGNORE INTO saved_accounts (device_hash, user_id)
            VALUES (?, ?)
        """, (hashed_key, user_id))
        db.commit()
    finally:
        db.close()

    response = make_response(redirect(url_for("settings.settings_home")))

    if new_cookie:
        response.set_cookie(
            DEVICE_COOKIE,
            raw_key,
            max_age=60 * 60 * 24 * 365,
            httponly=True,
            secure=bool(os.environ.get("RENDER")),
            samesite="Lax"
        )

    flash("This account is saved on this device.", "success")
    return response


@settings_bp.route("/settings/accounts/switch/<int:account_id>", methods=["POST"])
def switch_saved_account(account_id):
    if not logged_in():
        return redirect(url_for("login"))

    raw_key = request.cookies.get(DEVICE_COOKIE)
    hashed_key = device_hash(raw_key)

    if not hashed_key:
        flash("No saved accounts were found on this device.", "error")
        return redirect(url_for("settings.settings_home"))

    db = get_db()
    try:
        user = db.execute("""
            SELECT users.id, users.username
            FROM saved_accounts
            JOIN users ON users.id = saved_accounts.user_id
            WHERE saved_accounts.device_hash = ?
              AND users.id = ?
        """, (hashed_key, account_id)).fetchone()
    finally:
        db.close()

    if not user:
        abort(403)

    session.clear()
    session["user_id"] = user["id"]
    session["username"] = user["username"]

    flash("Account switched.", "success")
    return redirect(url_for("settings.settings_home"))


@settings_bp.route("/settings/accounts/remove/<int:account_id>", methods=["POST"])
def remove_saved_account(account_id):
    if not logged_in():
        return redirect(url_for("login"))

    hashed_key = device_hash(request.cookies.get(DEVICE_COOKIE))

    if not hashed_key:
        return redirect(url_for("settings.settings_home"))

    db = get_db()
    try:
        db.execute("""
            DELETE FROM saved_accounts
            WHERE device_hash = ? AND user_id = ?
        """, (hashed_key, account_id))
        db.commit()
    finally:
        db.close()

    flash("Saved account removed from this device.", "success")
    return redirect(url_for("settings.settings_home"))
