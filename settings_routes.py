
import os
import secrets

from flask import (
    Blueprint, current_app, render_template, request,
    redirect, url_for, session, flash,
    send_from_directory, abort
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from database import get_db

settings_bp = Blueprint("settings", __name__)

ALLOWED_WALLPAPER_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
MAX_WALLPAPER_SIZE = 5 * 1024 * 1024


def wallpaper_folder():
    folder = os.path.join(
        current_app.instance_path, "uploads", "chat_wallpapers"
    )
    os.makedirs(folder, exist_ok=True)
    return folder


def allowed_wallpaper(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower()
        in ALLOWED_WALLPAPER_EXTENSIONS
    )


def init_settings_table():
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
                FOREIGN KEY(user_id) REFERENCES users(id)
                    ON DELETE CASCADE
            )
        """)
        db.commit()
    finally:
        db.close()


def get_user_settings(user_id):
    db = get_db()
    try:
        user = db.execute(
            "SELECT id FROM users WHERE id = ?", (user_id,)
        ).fetchone()

        if not user:
            return {
                "wallpaper_filename": None,
                "enter_to_send": 0,
                "message_notifications": 1,
                "call_notifications": 1,
                "notification_preview": 1
            }

        db.execute("""
            INSERT OR IGNORE INTO user_settings (user_id)
            VALUES (?)
        """, (user_id,))
        db.commit()

        settings = db.execute("""
            SELECT * FROM user_settings WHERE user_id = ?
        """, (user_id,)).fetchone()

        return dict(settings)
    finally:
        db.close()


def remove_old_wallpaper(filename):
    if not filename:
        return
    path = os.path.join(wallpaper_folder(), filename)
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


@settings_bp.route("/settings", methods=["GET", "POST"])
def settings_home():
    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]

    db = get_db()
    try:
        user = db.execute(
            "SELECT id FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    finally:
        db.close()

    if not user:
        session.clear()
        flash("Please log in again.")
        return redirect(url_for("login"))

    if request.method == "POST":
        section = request.form.get("section", "")

        if section == "chats":
            enter_to_send = int(
                request.form.get("enter_to_send") == "on"
            )
            uploaded = request.files.get("wallpaper")
            new_filename = None

            if uploaded and uploaded.filename:
                original = secure_filename(uploaded.filename)

                if not allowed_wallpaper(original):
                    flash("Choose a JPG, PNG, WEBP or GIF image.")
                    return redirect(url_for("settings.settings_home"))

                uploaded.stream.seek(0, os.SEEK_END)
                size = uploaded.stream.tell()
                uploaded.stream.seek(0)

                if size > MAX_WALLPAPER_SIZE:
                    flash("Wallpaper must be 5 MB or smaller.")
                    return redirect(url_for("settings.settings_home"))

                extension = original.rsplit(".", 1)[1].lower()
                new_filename = secrets.token_hex(16) + "." + extension

                uploaded.save(
                    os.path.join(wallpaper_folder(), new_filename)
                )

            db = get_db()
            try:
                db.execute("""
                    INSERT OR IGNORE INTO user_settings (user_id)
                    VALUES (?)
                """, (user_id,))

                if new_filename:
                    db.execute("""
                        UPDATE user_settings
                        SET wallpaper_filename = ?, enter_to_send = ?
                        WHERE user_id = ?
                    """, (new_filename, enter_to_send, user_id))
                else:
                    db.execute("""
                        UPDATE user_settings
                        SET enter_to_send = ?
                        WHERE user_id = ?
                    """, (enter_to_send, user_id))

                db.commit()
            except Exception:
                db.rollback()
                if new_filename:
                    remove_old_wallpaper(new_filename)
                raise
            finally:
                db.close()

            flash("Chat settings saved.")
            return redirect(url_for("settings.settings_home") + "#chats")

        if section == "remove_wallpaper":
            db = get_db()
            try:
                current = db.execute("""
                    SELECT wallpaper_filename FROM user_settings
                    WHERE user_id = ?
                """, (user_id,)).fetchone()

                old_filename = current["wallpaper_filename"] if current else None

                db.execute("""
                    UPDATE user_settings
                    SET wallpaper_filename = NULL
                    WHERE user_id = ?
                """, (user_id,))
                db.commit()
            finally:
                db.close()

            remove_old_wallpaper(old_filename)
            flash("Wallpaper reset.")
            return redirect(url_for("settings.settings_home") + "#chats")

        if section == "notifications":
            db = get_db()
            try:
                db.execute("""
                    INSERT OR IGNORE INTO user_settings (user_id)
                    VALUES (?)
                """, (user_id,))

                db.execute("""
                    UPDATE user_settings
                    SET message_notifications = ?,
                        call_notifications = ?,
                        notification_preview = ?
                    WHERE user_id = ?
                """, (
                    int(request.form.get("message_notifications") == "on"),
                    int(request.form.get("call_notifications") == "on"),
                    int(request.form.get("notification_preview") == "on"),
                    user_id
                ))
                db.commit()
            finally:
                db.close()

            flash("Notification settings saved.")
            return redirect(url_for("settings.settings_home") + "#notifications")

        if section == "security":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")

            if len(new_password) < 8:
                flash("Password must contain at least 8 characters.")
                return redirect(url_for("settings.settings_home") + "#security")

            if new_password != confirm_password:
                flash("Passwords do not match.")
                return redirect(url_for("settings.settings_home") + "#security")

            db = get_db()
            try:
                user = db.execute(
                    "SELECT password FROM users WHERE id = ?", (user_id,)
                ).fetchone()

                if not user or not check_password_hash(
                    user["password"], current_password
                ):
                    flash("Current password is incorrect.")
                    return redirect(url_for("settings.settings_home") + "#security")

                db.execute("""
                    UPDATE users SET password = ? WHERE id = ?
                """, (generate_password_hash(new_password), user_id))
                db.commit()
            finally:
                db.close()

            flash("Password changed successfully.")
            return redirect(url_for("settings.settings_home") + "#security")

    settings = get_user_settings(user_id)

    return render_template(
        "settings.html",
        settings=settings,
        username=session.get("username", "User")
    )


@settings_bp.route("/settings/wallpaper/<filename>")
def settings_wallpaper(filename):
    if "user_id" not in session:
        abort(403)

    db = get_db()
    try:
        settings = db.execute("""
            SELECT wallpaper_filename FROM user_settings
            WHERE user_id = ?
        """, (session["user_id"],)).fetchone()
    finally:
        db.close()

    if not settings or settings["wallpaper_filename"] != filename:
        abort(404)

    return send_from_directory(wallpaper_folder(), filename)
