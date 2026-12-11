
import os
import secrets

from flask import (
    Blueprint, current_app, render_template, request,
    redirect, url_for, session, flash, send_from_directory, abort
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from database import get_db


settings_bp = Blueprint("settings", __name__)

ALLOWED_WALLPAPER_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "gif"}
MAX_WALLPAPER_SIZE = 5 * 1024 * 1024


def wallpaper_folder():
    folder = os.path.join(
        current_app.instance_path,
        "uploads",
        "chat_wallpapers"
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
        db.execute(
            "INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)",
            (user_id,)
        )
        db.commit()

        settings = db.execute(
            "SELECT * FROM user_settings WHERE user_id = ?",
            (user_id,)
        ).fetchone()

        return dict(settings)
    finally:
        db.close()


def remove_old_wallpaper(filename):
    if not filename:
        return

    folder = wallpaper_folder()
    path = os.path.join(folder, filename)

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

    if request.method == "POST":
        section = request.form.get("section", "")

        # Save chat preferences and optional gallery wallpaper.
        if section == "chats":
            enter_to_send = 1 if request.form.get("enter_to_send") == "on" else 0
            uploaded_file = request.files.get("wallpaper")
            new_filename = None

            if uploaded_file and uploaded_file.filename:
                original_name = secure_filename(uploaded_file.filename)

                if not allowed_wallpaper(original_name):
                    flash("Choose a JPG, PNG, WEBP or GIF image.", "error")
                    return redirect(url_for("settings.settings_home") + "#chats")

                uploaded_file.stream.seek(0, os.SEEK_END)
                file_size = uploaded_file.stream.tell()
                uploaded_file.stream.seek(0)

                if file_size > MAX_WALLPAPER_SIZE:
                    flash("Wallpaper must be 5 MB or smaller.", "error")
                    return redirect(url_for("settings.settings_home") + "#chats")

                extension = original_name.rsplit(".", 1)[1].lower()
                new_filename = secrets.token_hex(16) + "." + extension

                try:
                    uploaded_file.save(
                        os.path.join(wallpaper_folder(), new_filename)
                    )
                except OSError:
                    flash("Could not save that wallpaper. Try again.", "error")
                    return redirect(url_for("settings.settings_home") + "#chats")

            db = get_db()
            old_filename = None

            try:
                db.execute(
                    "INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)",
                    (user_id,)
                )

                current = db.execute(
                    "SELECT wallpaper_filename FROM user_settings WHERE user_id = ?",
                    (user_id,)
                ).fetchone()

                old_filename = current["wallpaper_filename"]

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
                flash("Could not save your chat settings.", "error")
                return redirect(url_for("settings.settings_home") + "#chats")

            finally:
                db.close()

            if new_filename and old_filename:
                remove_old_wallpaper(old_filename)

            flash("Chat settings saved.", "success")
            return redirect(url_for("settings.settings_home") + "#chats")

        # Remove the current wallpaper.
        if section == "remove_wallpaper":
            db = get_db()
            old_filename = None

            try:
                current = db.execute(
                    "SELECT wallpaper_filename FROM user_settings WHERE user_id = ?",
                    (user_id,)
                ).fetchone()

                if current:
                    old_filename = current["wallpaper_filename"]

                db.execute("""
                    UPDATE user_settings
                    SET wallpaper_filename = NULL
                    WHERE user_id = ?
                """, (user_id,))
                db.commit()

            finally:
                db.close()

            remove_old_wallpaper(old_filename)
            flash("Your chat wallpaper has been reset.", "success")
            return redirect(url_for("settings.settings_home") + "#chats")

        # Save notification preferences.
        if section == "notifications":
            message_notifications = (
                1 if request.form.get("message_notifications") == "on" else 0
            )
            call_notifications = (
                1 if request.form.get("call_notifications") == "on" else 0
            )
            notification_preview = (
                1 if request.form.get("notification_preview") == "on" else 0
            )

            db = get_db()
            try:
                db.execute(
                    "INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)",
                    (user_id,)
                )
                db.execute("""
                    UPDATE user_settings
                    SET message_notifications = ?,
                        call_notifications = ?,
                        notification_preview = ?
                    WHERE user_id = ?
                """, (
                    message_notifications,
                    call_notifications,
                    notification_preview,
                    user_id
                ))
                db.commit()
            finally:
                db.close()

            flash("Notification preferences saved.", "success")
            return redirect(url_for("settings.settings_home") + "#notifications")

        # Change account password.
        if section == "security":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")

            if len(new_password) < 8:
                flash("Your new password must be at least 8 characters.", "error")
                return redirect(url_for("settings.settings_home") + "#security")

            if new_password != confirm_password:
                flash("The new passwords do not match.", "error")
                return redirect(url_for("settings.settings_home") + "#security")

            db = get_db()
            try:
                user = db.execute(
                    "SELECT password FROM users WHERE id = ?",
                    (user_id,)
                ).fetchone()

                if not user or not check_password_hash(
                    user["password"], current_password
                ):
                    flash("Your current password is incorrect.", "error")
                    return redirect(
                        url_for("settings.settings_home") + "#security"
                    )

                db.execute(
                    "UPDATE users SET password = ? WHERE id = ?",
                    (generate_password_hash(new_password), user_id)
                )
                db.commit()

            finally:
                db.close()

            flash("Your password has been changed.", "success")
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
        settings = db.execute(
            "SELECT wallpaper_filename FROM user_settings WHERE user_id = ?",
            (session["user_id"],)
        ).fetchone()
    finally:
        db.close()

    if not settings or settings["wallpaper_filename"] != filename:
        abort(404)

    return send_from_directory(wallpaper_folder(), filename)
