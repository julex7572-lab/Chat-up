
import os
import re
import secrets
import shutil

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, send_from_directory, abort
)
from flask_socketio import SocketIO, emit, join_room, disconnect
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from database import get_db, create_tables
from settings_routes import (
    settings_bp,
    init_settings_table,
    get_user_settings
)


# =====================================================
# APP CONFIGURATION
# =====================================================

app = Flask(__name__)

secret_key = os.environ.get("SECRET_KEY")

if not secret_key:
    if os.environ.get("RENDER"):
        raise RuntimeError(
            "SECRET_KEY must be set in Render environment variables."
        )
    secret_key = secrets.token_hex(32)

app.secret_key = secret_key

app.config.update(
    MAX_CONTENT_LENGTH=50 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),
    SESSION_COOKIE_SAMESITE="Lax"
)

csrf = CSRFProtect(app)

socketio = SocketIO(
    app,
    async_mode="threading",
    cors_allowed_origins=None
)

app.register_blueprint(settings_bp)


# =====================================================
# PRIVATE UPLOAD DIRECTORIES
# =====================================================

UPLOAD_ROOT = os.path.join(app.instance_path, "uploads")

VIDEO_FOLDER = os.path.join(UPLOAD_ROOT, "videos")
IMAGE_FOLDER = os.path.join(UPLOAD_ROOT, "images")
VOICE_FOLDER = os.path.join(UPLOAD_ROOT, "voices")
DOCUMENT_FOLDER = os.path.join(UPLOAD_ROOT, "documents")
STATUS_FOLDER = os.path.join(UPLOAD_ROOT, "statuses")

for folder in (
    VIDEO_FOLDER,
    IMAGE_FOLDER,
    VOICE_FOLDER,
    DOCUMENT_FOLDER,
    STATUS_FOLDER
):
    os.makedirs(folder, exist_ok=True)

OLD_UPLOAD_ROOT = os.path.join(
    app.root_path, "static", "uploads"
)

for category in (
    "videos",
    "images",
    "voices",
    "documents",
    "statuses"
):
    old_folder = os.path.join(OLD_UPLOAD_ROOT, category)
    new_folder = os.path.join(UPLOAD_ROOT, category)

    if os.path.isdir(old_folder):
        for filename in os.listdir(old_folder):
            old_path = os.path.join(old_folder, filename)
            new_path = os.path.join(new_folder, filename)

            if os.path.isfile(old_path) and not os.path.exists(new_path):
                try:
                    shutil.move(old_path, new_path)
                except OSError:
                    app.logger.exception(
                        "Could not migrate upload: %s",
                        filename
                    )


ALLOWED_VIDEO = {"mp4", "webm", "mov"}
ALLOWED_IMAGE = {"jpg", "jpeg", "png", "webp", "gif"}
ALLOWED_PROFILE_IMAGE = {"jpg", "jpeg", "png", "webp"}
ALLOWED_AUDIO = {"webm", "ogg", "mp3", "wav", "m4a", "mp4"}

ALLOWED_DOCUMENT = {
    "pdf", "doc", "docx", "txt",
    "xls", "xlsx", "ppt", "pptx", "csv"
}


# =====================================================
# DATABASE SETUP
# =====================================================

create_tables()


def run_chatup_migrations():
    db = get_db()

    try:
        message_columns = {
            row["name"]
            for row in db.execute(
                "PRAGMA table_info(messages)"
            ).fetchall()
        }

        if "deleted_for_everyone" not in message_columns:
            db.execute("""
                ALTER TABLE messages
                ADD COLUMN deleted_for_everyone
                INTEGER NOT NULL DEFAULT 0
            """)

        attachment_columns = {
            row["name"]
            for row in db.execute(
                "PRAGMA table_info(message_attachments)"
            ).fetchall()
        }

        if "view_once" not in attachment_columns:
            db.execute("""
                ALTER TABLE message_attachments
                ADD COLUMN view_once INTEGER NOT NULL DEFAULT 0
            """)

        if "viewed_at" not in attachment_columns:
            db.execute("""
                ALTER TABLE message_attachments
                ADD COLUMN viewed_at TIMESTAMP
            """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS message_deletions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(message_id, user_id),
                FOREIGN KEY(message_id) REFERENCES messages(id),
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_message_deletions_user
            ON message_deletions(user_id, message_id)
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_attachments_filename
            ON message_attachments(filename)
        """)

        db.commit()

    except Exception:
        db.rollback()
        app.logger.exception("ChatUp migration failed")
        raise

    finally:
        db.close()


run_chatup_migrations()
init_settings_table()


# =====================================================
# GENERAL HELPERS
# =====================================================

def logged_in():
    return "user_id" in session


def user_room(user_id):
    return f"user_{user_id}"


def normalize_phone(phone):
    return re.sub(r"\D", "", phone or "")


def chat_url(user_id):
    return url_for("chat", user_id=user_id)


def is_blocked(db, user_a, user_b):
    if not user_a or not user_b or user_a == user_b:
        return False

    blocked = db.execute("""
        SELECT id
        FROM blocked_users
        WHERE
            (blocker_id = ? AND blocked_id = ?)
            OR
            (blocker_id = ? AND blocked_id = ?)
        LIMIT 1
    """, (
        user_a,
        user_b,
        user_b,
        user_a
    )).fetchone()

    return blocked is not None


def are_friends(db, user_a, user_b):
    """Check whether two users have an accepted friendship."""

    if not user_a or not user_b or user_a == user_b:
        return False

    low_id = min(user_a, user_b)
    high_id = max(user_a, user_b)

    friendship = db.execute("""
        SELECT id
        FROM friends
        WHERE user1_id = ?
        AND user2_id = ?
        LIMIT 1
    """, (
        low_id,
        high_id
    )).fetchone()

    return (
        friendship is not None
        and not is_blocked(db, user_a, user_b)
    )


def create_friendship(db, user_a, user_b):
    """Create a friendship using the database's ordered ID format."""

    if not user_a or not user_b or user_a == user_b:
        return False

    if is_blocked(db, user_a, user_b):
        return False

    low_id = min(user_a, user_b)
    high_id = max(user_a, user_b)

    db.execute("""
        INSERT OR IGNORE INTO friends
        (user1_id, user2_id)
        VALUES (?, ?)
    """, (
        low_id,
        high_id
    ))

    return True


def get_people_for_user(db, current_id):
    """Return accepted friends only."""

    return db.execute("""
        SELECT
            u.id,
            u.username,
            u.uid,
            u.display_name,
            u.profile_picture
        FROM users u

        JOIN friends f
        ON (
            (f.user1_id = ? AND f.user2_id = u.id)
            OR
            (f.user2_id = ? AND f.user1_id = u.id)
        )

        WHERE u.id != ?

        AND NOT EXISTS (
            SELECT 1
            FROM blocked_users b
            WHERE
                (b.blocker_id = ? AND b.blocked_id = u.id)
                OR
                (b.blocker_id = u.id AND b.blocked_id = ?)
        )

        ORDER BY u.username COLLATE NOCASE
    """, (
        current_id,
        current_id,
        current_id,
        current_id,
        current_id
    )).fetchall()


def get_friend_users(db, current_id):
    return get_people_for_user(db, current_id)


def save_upload(file, folder, allowed_extensions):
    if not file or not file.filename:
        return None

    original = secure_filename(file.filename)

    if not original:
        return None

    extension = os.path.splitext(original)[1].lower().lstrip(".")

    if extension not in allowed_extensions:
        return None

    filename = (
        str(session["user_id"])
        + "_"
        + secrets.token_hex(16)
        + "."
        + extension
    )

    path = os.path.join(folder, filename)

    try:
        file.save(path)

        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            if os.path.exists(path):
                os.remove(path)
            return None

        return filename

    except Exception:
        app.logger.exception("File upload failed")

        if os.path.exists(path):
            os.remove(path)

        return None


def delete_upload(folder, filename):
    if not filename:
        return

    path = os.path.join(folder, filename)

    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            app.logger.exception("Could not delete upload")


def get_private_recipient(user_id=None, username=None):
    """Only allow private chats with accepted friends."""

    if not logged_in():
        return None

    db = get_db()

    try:
        recipient = None
        current_id = session["user_id"]

        if user_id:
            recipient = db.execute("""
                SELECT
                    id,
                    username,
                    uid,
                    display_name,
                    profile_picture
                FROM users
                WHERE id = ?
                AND id != ?
            """, (
                user_id,
                current_id
            )).fetchone()

        elif username:
            matches = db.execute("""
                SELECT
                    id,
                    username,
                    uid,
                    display_name,
                    profile_picture
                FROM users
                WHERE username = ? COLLATE NOCASE
                AND id != ?
                LIMIT 2
            """, (
                username,
                current_id
            )).fetchall()

            if len(matches) == 1:
                recipient = matches[0]

        if recipient and are_friends(
            db,
            current_id,
            recipient["id"]
        ):
            return recipient

        return None

    finally:
        db.close()


def expire_ringing_calls(db):
    db.execute("""
        UPDATE calls
        SET status = 'missed',
            ended_at = CURRENT_TIMESTAMP
        WHERE status = 'ringing'
        AND datetime(started_at) <= datetime('now', '-60 seconds')
    """)


# =====================================================
# SOCKET.IO AUTHENTICATION
# =====================================================

@socketio.on("connect")
def socket_connect(auth=None):
    if not logged_in():
        disconnect()
        return False

    join_room(user_room(session["user_id"]))


# =====================================================
# CALL SOCKET EVENTS
# =====================================================

@socketio.on("call_user")
def call_user(data):
    if not logged_in() or not isinstance(data, dict):
        emit("call_error", {
            "message": "Please log in first."
        })
        return

    try:
        receiver_id = int(data.get("receiver_id"))
    except (TypeError, ValueError):
        emit("call_error", {
            "message": "Invalid recipient."
        })
        return

    call_type = data.get("call_type", "voice")
    caller_id = session["user_id"]

    if call_type not in ("voice", "video"):
        emit("call_error", {
            "message": "Invalid call type."
        })
        return

    if receiver_id == caller_id:
        emit("call_error", {
            "message": "You cannot call yourself."
        })
        return

    db = get_db()

    try:
        expire_ringing_calls(db)

        receiver = db.execute("""
            SELECT id, username
            FROM users
            WHERE id = ?
        """, (receiver_id,)).fetchone()

        caller = db.execute("""
            SELECT username
            FROM users
            WHERE id = ?
        """, (caller_id,)).fetchone()

        if not receiver or not caller:
            db.commit()
            emit("call_error", {
                "message": "User not found."
            })
            return

        if not are_friends(db, caller_id, receiver_id):
            db.commit()
            emit("call_error", {
                "message": "You can only call accepted friends."
            })
            return

        active_call = db.execute("""
            SELECT id
            FROM calls
            WHERE status IN ('ringing', 'ongoing')
            AND (
                caller_id IN (?, ?)
                OR receiver_id IN (?, ?)
            )
            LIMIT 1
        """, (
            caller_id,
            receiver_id,
            caller_id,
            receiver_id
        )).fetchone()

        if active_call:
            db.commit()
            emit("call_error", {
                "message": "One of these users is already in a call."
            })
            return

        cursor = db.execute("""
            INSERT INTO calls
            (caller_id, receiver_id, call_type, status)
            VALUES (?, ?, ?, 'ringing')
        """, (
            caller_id,
            receiver_id,
            call_type
        ))

        call_id = cursor.lastrowid
        db.commit()

        call_data = {
            "call_id": call_id,
            "caller_id": caller_id,
            "caller_username": caller["username"],
            "receiver_id": receiver_id,
            "receiver_username": receiver["username"],
            "call_type": call_type
        }

        socketio.emit(
            "incoming_call",
            call_data,
            room=user_room(receiver_id)
        )

        emit("call_started", call_data)

    except Exception:
        db.rollback()
        app.logger.exception("Call creation failed")
        emit("call_error", {
            "message": "Could not start the call."
        })

    finally:
        db.close()


@socketio.on("accept_call")
def accept_call(data):
    if not logged_in() or not isinstance(data, dict):
        return

    try:
        call_id = int(data.get("call_id"))
    except (TypeError, ValueError):
        return

    current_id = session["user_id"]
    db = get_db()

    try:
        expire_ringing_calls(db)

        call = db.execute("""
            SELECT *
            FROM calls
            WHERE id = ?
            AND receiver_id = ?
            AND status = 'ringing'
        """, (
            call_id,
            current_id
        )).fetchone()

        if not call:
            db.commit()
            emit("call_error", {
                "message": "This call is no longer available."
            })
            return

        if not are_friends(
            db,
            current_id,
            call["caller_id"]
        ):
            db.execute("""
                UPDATE calls
                SET status = 'rejected',
                    ended_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (call_id,))

            db.commit()

            emit("call_error", {
                "message": "This caller is unavailable."
            })
            return

        db.execute("""
            UPDATE calls
            SET status = 'ongoing'
            WHERE id = ?
            AND status = 'ringing'
        """, (call_id,))

        db.commit()

        payload = {
            "call_id": call_id,
            "receiver_id": current_id
        }

        socketio.emit(
            "call_accepted",
            payload,
            room=user_room(call["caller_id"])
        )

        emit("call_accepted", payload)

    except Exception:
        db.rollback()
        app.logger.exception("Accept call failed")
        emit("call_error", {
            "message": "Could not accept the call."
        })

    finally:
        db.close()


@socketio.on("reject_call")
def reject_call(data):
    if not logged_in() or not isinstance(data, dict):
        return

    try:
        call_id = int(data.get("call_id"))
    except (TypeError, ValueError):
        return

    current_id = session["user_id"]
    db = get_db()

    try:
        call = db.execute("""
            SELECT *
            FROM calls
            WHERE id = ?
            AND receiver_id = ?
            AND status = 'ringing'
        """, (
            call_id,
            current_id
        )).fetchone()

        if not call:
            return

        db.execute("""
            UPDATE calls
            SET status = 'rejected',
                ended_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (call_id,))

        db.commit()

        socketio.emit(
            "call_rejected",
            {"call_id": call_id},
            room=user_room(call["caller_id"])
        )

    except Exception:
        db.rollback()
        app.logger.exception("Reject call failed")

    finally:
        db.close()


@socketio.on("cancel_call")
def cancel_call(data):
    if not logged_in() or not isinstance(data, dict):
        return

    try:
        call_id = int(data.get("call_id"))
    except (TypeError, ValueError):
        return

    current_id = session["user_id"]
    db = get_db()

    try:
        call = db.execute("""
            SELECT *
            FROM calls
            WHERE id = ?
            AND caller_id = ?
            AND status = 'ringing'
        """, (
            call_id,
            current_id
        )).fetchone()

        if not call:
            return

        db.execute("""
            UPDATE calls
            SET status = 'missed',
                ended_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (call_id,))

        db.commit()

        socketio.emit(
            "call_ended",
            {
                "call_id": call_id,
                "reason": "cancelled"
            },
            room=user_room(call["receiver_id"])
        )

    except Exception:
        db.rollback()
        app.logger.exception("Cancel call failed")

    finally:
        db.close()


@socketio.on("end_call")
def end_call(data):
    if not logged_in() or not isinstance(data, dict):
        return

    try:
        call_id = int(data.get("call_id"))
    except (TypeError, ValueError):
        return

    current_id = session["user_id"]
    db = get_db()

    try:
        call = db.execute("""
            SELECT *
            FROM calls
            WHERE id = ?
            AND (caller_id = ? OR receiver_id = ?)
            AND status IN ('ringing', 'ongoing')
        """, (
            call_id,
            current_id,
            current_id
        )).fetchone()

        if not call:
            return

        other_user = (
            call["receiver_id"]
            if current_id == call["caller_id"]
            else call["caller_id"]
        )

        new_status = (
            "missed"
            if call["status"] == "ringing"
            else "ended"
        )

        db.execute("""
            UPDATE calls
            SET status = ?,
                ended_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (
            new_status,
            call_id
        ))

        db.commit()

        payload = {
            "call_id": call_id,
            "reason": new_status
        }

        socketio.emit(
            "call_ended",
            payload,
            room=user_room(other_user)
        )

        emit("call_ended", payload)

    except Exception:
        db.rollback()
        app.logger.exception("End call failed")

    finally:
        db.close()


def get_call_for_user(call_id, current_id):
    db = get_db()

    try:
        call = db.execute("""
            SELECT *
            FROM calls
            WHERE id = ?
            AND (caller_id = ? OR receiver_id = ?)
            AND status = 'ongoing'
        """, (
            call_id,
            current_id,
            current_id
        )).fetchone()

        if not call:
            return None

        other_user = (
            call["receiver_id"]
            if current_id == call["caller_id"]
            else call["caller_id"]
        )

        if not are_friends(db, current_id, other_user):
            return None

        return call

    finally:
        db.close()


def relay_call_signal(event_name, data, field_name):
    if not logged_in() or not isinstance(data, dict):
        return

    try:
        call_id = int(data.get("call_id"))
    except (TypeError, ValueError):
        return

    signal_data = data.get(field_name)

    if signal_data is None or len(str(signal_data)) > 100000:
        return

    current_id = session["user_id"]
    call = get_call_for_user(call_id, current_id)

    if not call:
        return

    other_user = (
        call["receiver_id"]
        if current_id == call["caller_id"]
        else call["caller_id"]
    )

    socketio.emit(
        event_name,
        {
            "call_id": call_id,
            field_name: signal_data,
            "from_user_id": current_id
        },
        room=user_room(other_user)
    )


@socketio.on("webrtc_offer")
def webrtc_offer(data):
    relay_call_signal("webrtc_offer", data, "offer")


@socketio.on("webrtc_answer")
def webrtc_answer(data):
    relay_call_signal("webrtc_answer", data, "answer")


@socketio.on("ice_candidate")
def ice_candidate(data):
    relay_call_signal("ice_candidate", data, "candidate")


# =====================================================
# HOME / RECENT CHATS
# =====================================================

@app.route("/")
def home():
    chats = []

    if logged_in():
        current_id = session["user_id"]
        db = get_db()

        try:
            chats = db.execute("""
                SELECT
                    u.id,
                    u.username,
                    u.uid,
                    u.display_name,
                    u.profile_picture,

                    (
                        SELECT
                            CASE
                                WHEN m.deleted_for_everyone = 1
                                THEN 'This message was deleted'
                                ELSE m.message
                            END
                        FROM messages m
                        WHERE (
                            (m.sender_id = u.id AND m.receiver_id = ?)
                            OR
                            (m.sender_id = ? AND m.receiver_id = u.id)
                        )
                        AND NOT EXISTS (
                            SELECT 1
                            FROM message_deletions d
                            WHERE d.message_id = m.id
                            AND d.user_id = ?
                        )
                        ORDER BY m.id DESC
                        LIMIT 1
                    ) AS last_message,

                    (
                        SELECT m.created_at
                        FROM messages m
                        WHERE (
                            (m.sender_id = u.id AND m.receiver_id = ?)
                            OR
                            (m.sender_id = ? AND m.receiver_id = u.id)
                        )
                        AND NOT EXISTS (
                            SELECT 1
                            FROM message_deletions d
                            WHERE d.message_id = m.id
                            AND d.user_id = ?
                        )
                        ORDER BY m.id DESC
                        LIMIT 1
                    ) AS last_time

                FROM users u

                WHERE u.id != ?

                AND EXISTS (
                    SELECT 1
                    FROM friends f
                    WHERE
                        (f.user1_id = u.id AND f.user2_id = ?)
                        OR
                        (f.user2_id = u.id AND f.user1_id = ?)
                )

                AND EXISTS (
                    SELECT 1
                    FROM messages m
                    WHERE
                        (m.sender_id = u.id AND m.receiver_id = ?)
                        OR
                        (m.sender_id = ? AND m.receiver_id = u.id)
                )

                AND NOT EXISTS (
                    SELECT 1
                    FROM blocked_users b
                    WHERE
                        (b.blocker_id = ? AND b.blocked_id = u.id)
                        OR
                        (b.blocker_id = u.id AND b.blocked_id = ?)
                )

                ORDER BY (
                    SELECT MAX(m.id)
                    FROM messages m
                    WHERE (
                        (m.sender_id = u.id AND m.receiver_id = ?)
                        OR
                        (m.sender_id = ? AND m.receiver_id = u.id)
                    )
                    AND NOT EXISTS (
                        SELECT 1
                        FROM message_deletions d
                        WHERE d.message_id = m.id
                        AND d.user_id = ?
                    )
                ) DESC, u.username COLLATE NOCASE
            """, (
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id,
                current_id
            )).fetchall()

        finally:
            db.close()

    return render_template(
        "index.html",
        chats=chats,
        logged_in=logged_in(),
        username=session.get("username")
    )


# =====================================================
# SIGNUP
# =====================================================

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")

        if not re.fullmatch(r"[A-Za-z0-9_]{3,30}", username):
            flash("Username must be 3–30 characters.")
            return redirect(url_for("signup"))

        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            flash("Enter a valid email address.")
            return redirect(url_for("signup"))

        if not re.fullmatch(r"\+?[0-9 ()-]{7,20}", phone):
            flash("Enter a valid phone number.")
            return redirect(url_for("signup"))

        if len(password) < 8:
            flash("Password must contain at least 8 characters.")
            return redirect(url_for("signup"))

        db = get_db()

        try:
            existing = db.execute("""
                SELECT COUNT(*) AS total
                FROM users
                WHERE username = ? COLLATE NOCASE
            """, (username,)).fetchone()["total"]

            if existing >= 5:
                flash(
                    "This username already has five accounts. "
                    "Choose another."
                )
                return redirect(url_for("signup"))

            db.execute("""
                INSERT INTO users
                (username, email, phone, password)
                VALUES (?, ?, ?, ?)
            """, (
                username,
                email,
                phone,
                generate_password_hash(password)
            ))

            db.commit()
            flash("Account created! Please log in.")
            return redirect(url_for("login"))

        except Exception as error:
            db.rollback()

            if "UNIQUE constraint failed: users.email" in str(error):
                flash("This email is already registered.")

            elif "UNIQUE constraint failed: users.phone" in str(error):
                flash("This phone number is already registered.")

            elif "five accounts" in str(error).lower():
                flash("This username already has five accounts.")

            else:
                app.logger.exception("Signup failed")
                flash("Could not create account.")

            return redirect(url_for("signup"))

        finally:
            db.close()

    return render_template("signup.html")


# =====================================================
# LOGIN
# =====================================================

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        identity = (
            request.form.get("login")
            or request.form.get("identity")
            or ""
        ).strip()

        password = request.form.get("password", "")

        db = get_db()
        user = None

        try:
            candidates = db.execute("""
                SELECT *
                FROM users
                WHERE username = ? COLLATE NOCASE
                   OR email = ? COLLATE NOCASE
                   OR phone = ?
                ORDER BY id
            """, (
                identity,
                identity.lower(),
                identity
            )).fetchall()

            for candidate in candidates:
                if check_password_hash(
                    candidate["password"],
                    password
                ):
                    user = candidate
                    break

        finally:
            db.close()

        if user:
            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            return redirect(url_for("home"))

        flash("Incorrect username, email/phone or password.")

    return render_template("login.html")


# =====================================================
# PROFILE
# =====================================================

@app.route("/profile", methods=["GET", "POST"])
def profile():
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    db = get_db()

    try:
        user = db.execute(
            "SELECT * FROM users WHERE id = ?",
            (current_id,)
        ).fetchone()

        if not user:
            session.clear()
            return redirect(url_for("login"))

        if request.method == "POST":
            display_name = request.form.get(
                "display_name", ""
            ).strip()

            username = request.form.get(
                "username", ""
            ).strip()

            bio = request.form.get("bio", "").strip()

            if not display_name or len(display_name) > 50:
                flash(
                    "Display name must be between 1 and 50 characters."
                )
                return redirect(url_for("profile"))

            if not re.fullmatch(r"[A-Za-z0-9_]{3,30}", username):
                flash(
                    "Username must be 3–30 letters, numbers or underscores."
                )
                return redirect(url_for("profile"))

            if len(bio) > 160:
                flash("Bio cannot exceed 160 characters.")
                return redirect(url_for("profile"))

            duplicate_count = db.execute("""
                SELECT COUNT(*) AS total
                FROM users
                WHERE username = ? COLLATE NOCASE
                AND id != ?
            """, (
                username,
                current_id
            )).fetchone()["total"]

            if duplicate_count >= 5:
                flash("Five other accounts already use that username.")
                return redirect(url_for("profile"))

            old_picture = user["profile_picture"]
            new_picture = old_picture
            upload = request.files.get("profile_picture")

            if upload and upload.filename:
                new_picture = save_upload(
                    upload,
                    IMAGE_FOLDER,
                    ALLOWED_PROFILE_IMAGE
                )

                if not new_picture:
                    flash(
                        "Choose a JPG, JPEG, PNG or WEBP profile picture."
                    )
                    return redirect(url_for("profile"))

            try:
                db.execute("""
                    UPDATE users
                    SET display_name = ?,
                        username = ?,
                        bio = ?,
                        profile_picture = ?
                    WHERE id = ?
                """, (
                    display_name,
                    username,
                    bio,
                    new_picture,
                    current_id
                ))

                db.commit()
                session["username"] = username

                if old_picture and old_picture != new_picture:
                    delete_upload(IMAGE_FOLDER, old_picture)

                flash("Your profile has been updated.")
                return redirect(url_for("profile"))

            except Exception:
                db.rollback()

                if new_picture and new_picture != old_picture:
                    delete_upload(IMAGE_FOLDER, new_picture)

                app.logger.exception("Profile update failed")
                flash("Could not update your profile.")
                return redirect(url_for("profile"))

        user = db.execute(
            "SELECT * FROM users WHERE id = ?",
            (current_id,)
        ).fetchone()

    finally:
        db.close()

    return render_template("profile.html", user=user)


# =====================================================
# PROFILE PICTURE
# =====================================================

@app.route("/profile-picture/<filename>")
def profile_picture(filename):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    db = get_db()

    try:
        owner = db.execute("""
            SELECT id
            FROM users
            WHERE profile_picture = ?
        """, (filename,)).fetchone()

        if not owner:
            abort(404)

        if owner["id"] != current_id and is_blocked(
            db,
            current_id,
            owner["id"]
        ):
            abort(404)

    finally:
        db.close()

    return send_from_directory(IMAGE_FOLDER, filename)


# =====================================================
# FIND PEOPLE
# =====================================================

@app.route("/add-friends", methods=["GET", "POST"])
def add_friends():
    if not logged_in():
        return redirect(url_for("login"))

    results = []
    search_term = ""
    incoming_requests = []
    outgoing_requests = []

    current_id = session["user_id"]
    db = get_db()

    try:
        if request.method == "POST":
            search_term = request.form.get(
                "search", ""
            ).strip()

            if search_term:
                results = db.execute("""
                    SELECT
                        id,
                        username,
                        uid,
                        display_name,
                        profile_picture
                    FROM users
                    WHERE id != ?
                    AND (
                        username = ? COLLATE NOCASE
                        OR uid = ? COLLATE NOCASE
                    )
                    AND NOT EXISTS (
                        SELECT 1
                        FROM blocked_users b
                        WHERE
                            (b.blocker_id = ? AND b.blocked_id = users.id)
                            OR
                            (b.blocker_id = users.id AND b.blocked_id = ?)
                    )
                    ORDER BY username COLLATE NOCASE, id
                    LIMIT 10
                """, (
                    current_id,
                    search_term,
                    search_term,
                    current_id,
                    current_id
                )).fetchall()

                if not results:
                    phone_digits = normalize_phone(search_term)

                    if phone_digits:
                        candidates = db.execute("""
                            SELECT
                                id,
                                username,
                                uid,
                                phone,
                                display_name,
                                profile_picture
                            FROM users
                            WHERE id != ?
                            AND phone_search_enabled = 1
                            AND NOT EXISTS (
                                SELECT 1
                                FROM blocked_users b
                                WHERE
                                    (b.blocker_id = ? AND b.blocked_id = users.id)
                                    OR
                                    (b.blocker_id = users.id AND b.blocked_id = ?)
                            )
                        """, (
                            current_id,
                            current_id,
                            current_id
                        )).fetchall()

                        results = [
                            item for item in candidates
                            if normalize_phone(item["phone"]) == phone_digits
                        ]

        incoming_requests = db.execute("""
            SELECT
                fr.id AS request_id,
                fr.created_at,
                u.id AS user_id,
                u.username,
                u.uid,
                u.display_name,
                u.profile_picture
            FROM friend_requests fr
            JOIN users u ON u.id = fr.sender_id
            WHERE fr.receiver_id = ?
            AND fr.status = 'pending'
            AND NOT EXISTS (
                SELECT 1
                FROM blocked_users b
                WHERE
                    (b.blocker_id = ? AND b.blocked_id = u.id)
                    OR
                    (b.blocker_id = u.id AND b.blocked_id = ?)
            )
            ORDER BY fr.created_at DESC
        """, (
            current_id,
            current_id,
            current_id
        )).fetchall()

        outgoing_requests = db.execute("""
            SELECT
                fr.id AS request_id,
                fr.created_at,
                u.id AS user_id,
                u.username,
                u.uid,
                u.display_name,
                u.profile_picture
            FROM friend_requests fr
            JOIN users u ON u.id = fr.receiver_id
            WHERE fr.sender_id = ?
            AND fr.status = 'pending'
            ORDER BY fr.created_at DESC
        """, (current_id,)).fetchall()

    finally:
        db.close()

    return render_template(
        "add_friends.html",
        users=results,
        search_query=search_term,
        incoming_requests=incoming_requests,
        outgoing_requests=outgoing_requests
    )


# =====================================================
# SEND FRIEND REQUEST
# =====================================================

@app.route("/friend-request/<int:target_id>", methods=["POST"])
def send_friend_request(target_id):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]

    if target_id == current_id:
        flash("You cannot send a friend request to yourself.")
        return redirect(url_for("add_friends"))

    db = get_db()

    try:
        target = db.execute("""
            SELECT id
            FROM users
            WHERE id = ?
        """, (target_id,)).fetchone()

        if not target:
            flash("This account could not be found.")
            return redirect(url_for("add_friends"))

        if is_blocked(db, current_id, target_id):
            flash("You cannot send a request to this account.")
            return redirect(url_for("add_friends"))

        if are_friends(db, current_id, target_id):
            flash("You are already friends.")
            return redirect(url_for("add_friends"))

        # If the other person already sent a request,
        # accepting it creates the friendship.
        incoming = db.execute("""
            SELECT id
            FROM friend_requests
            WHERE sender_id = ?
            AND receiver_id = ?
            AND status = 'pending'
            LIMIT 1
        """, (
            target_id,
            current_id
        )).fetchone()

        if incoming:
            create_friendship(db, current_id, target_id)

            db.execute("""
                UPDATE friend_requests
                SET status = 'accepted',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (incoming["id"],))

            db.execute("""
                UPDATE friend_requests
                SET status = 'accepted',
                    updated_at = CURRENT_TIMESTAMP
                WHERE sender_id = ?
                AND receiver_id = ?
                AND status = 'pending'
            """, (
                current_id,
                target_id
            ))

            db.commit()
            flash("Friend request accepted. You are now friends.")
            return redirect(url_for("add_friends"))

        existing = db.execute("""
            SELECT id, status
            FROM friend_requests
            WHERE sender_id = ?
            AND receiver_id = ?
            LIMIT 1
        """, (
            current_id,
            target_id
        )).fetchone()

        if existing:
            if existing["status"] == "pending":
                flash("You have already sent a friend request.")

            else:
                db.execute("""
                    UPDATE friend_requests
                    SET status = 'pending',
                        created_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """, (existing["id"],))

                db.commit()
                flash("Friend request sent.")

            return redirect(url_for("add_friends"))

        db.execute("""
            INSERT INTO friend_requests
            (sender_id, receiver_id, status)
            VALUES (?, ?, 'pending')
        """, (
            current_id,
            target_id
        ))

        db.commit()
        flash("Friend request sent successfully.")

    except Exception:
        db.rollback()
        app.logger.exception("Sending friend request failed")
        flash("Could not send friend request.")

    finally:
        db.close()

    return redirect(url_for("add_friends"))


# =====================================================
# FRIEND REQUESTS PAGE
# =====================================================

@app.route("/friend-requests")
def friend_requests():
    if not logged_in():
        return redirect(url_for("login"))

    return redirect(url_for("add_friends"))


# =====================================================
# ACCEPT FRIEND REQUEST
# =====================================================

@app.route(
    "/friend-request/<int:request_id>/accept",
    methods=["POST"]
)
def accept_friend_request(request_id):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    db = get_db()

    try:
        friend_request = db.execute("""
            SELECT *
            FROM friend_requests
            WHERE id = ?
            AND receiver_id = ?
            AND status = 'pending'
        """, (
            request_id,
            current_id
        )).fetchone()

        if not friend_request:
            flash("This friend request is no longer available.")
            return redirect(url_for("add_friends"))

        sender_id = friend_request["sender_id"]

        if is_blocked(db, current_id, sender_id):
            flash("This account is blocked.")
            return redirect(url_for("add_friends"))

        if not create_friendship(db, current_id, sender_id):
            flash("Could not accept this friend request.")
            return redirect(url_for("add_friends"))

        db.execute("""
            UPDATE friend_requests
            SET status = 'accepted',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (request_id,))

        # Close any reverse pending request as well.
        db.execute("""
            UPDATE friend_requests
            SET status = 'accepted',
                updated_at = CURRENT_TIMESTAMP
            WHERE sender_id = ?
            AND receiver_id = ?
            AND status = 'pending'
        """, (
            current_id,
            sender_id
        ))

        db.commit()
        flash("Friend request accepted. You are now friends.")

    except Exception:
        db.rollback()
        app.logger.exception("Accept friend request failed")
        flash("Could not accept friend request.")

    finally:
        db.close()

    return redirect(url_for("add_friends"))


# =====================================================
# REJECT FRIEND REQUEST
# =====================================================

@app.route(
    "/friend-request/<int:request_id>/reject",
    methods=["POST"]
)
def reject_friend_request(request_id):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    db = get_db()

    try:
        result = db.execute("""
            UPDATE friend_requests
            SET status = 'rejected',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            AND receiver_id = ?
            AND status = 'pending'
        """, (
            request_id,
            current_id
        ))

        db.commit()

        if result.rowcount:
            flash("Friend request declined.")
        else:
            flash("This friend request is no longer available.")

    except Exception:
        db.rollback()
        app.logger.exception("Reject friend request failed")
        flash("Could not reject friend request.")

    finally:
        db.close()

    return redirect(url_for("add_friends"))


# =====================================================
# REMOVE FRIENDSHIP
# =====================================================

@app.route("/remove-friend/<int:friend_id>", methods=["POST"])
def remove_friend(friend_id):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]

    if friend_id == current_id:
        return redirect(url_for("home"))

    low_id = min(current_id, friend_id)
    high_id = max(current_id, friend_id)

    db = get_db()

    try:
        db.execute("""
            DELETE FROM friends
            WHERE user1_id = ?
            AND user2_id = ?
        """, (
            low_id,
            high_id
        ))

        db.execute("""
            UPDATE friend_requests
            SET status = 'rejected',
                updated_at = CURRENT_TIMESTAMP
            WHERE
                (sender_id = ? AND receiver_id = ?)
                OR
                (sender_id = ? AND receiver_id = ?)
            AND status = 'pending'
        """, (
            current_id,
            friend_id,
            friend_id,
            current_id
        ))

        db.commit()
        flash("Friend removed. Your chat history is unchanged.")

    except Exception:
        db.rollback()
        app.logger.exception("Remove friendship failed")
        flash("Could not remove this friend.")

    finally:
        db.close()

    return redirect(url_for("home"))


# =====================================================
# BLOCK USER
# =====================================================

@app.route("/block-user/<int:target_id>", methods=["POST"])
def block_user(target_id):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]

    if target_id == current_id:
        return redirect(url_for("home"))

    db = get_db()

    try:
        db.execute("""
            INSERT OR IGNORE INTO blocked_users
            (blocker_id, blocked_id)
            VALUES (?, ?)
        """, (
            current_id,
            target_id
        ))

        low_id = min(current_id, target_id)
        high_id = max(current_id, target_id)

        db.execute("""
            DELETE FROM friends
            WHERE user1_id = ?
            AND user2_id = ?
        """, (
            low_id,
            high_id
        ))

        db.execute("""
            DELETE FROM friend_requests
            WHERE
                (sender_id = ? AND receiver_id = ?)
                OR
                (sender_id = ? AND receiver_id = ?)
        """, (
            current_id,
            target_id,
            target_id,
            current_id
        ))

        active_calls = db.execute("""
            SELECT id, caller_id, receiver_id
            FROM calls
            WHERE status IN ('ringing', 'ongoing')
            AND (
                (caller_id = ? AND receiver_id = ?)
                OR
                (caller_id = ? AND receiver_id = ?)
            )
        """, (
            current_id,
            target_id,
            target_id,
            current_id
        )).fetchall()

        db.execute("""
            UPDATE calls
            SET status = 'ended',
                ended_at = CURRENT_TIMESTAMP
            WHERE status IN ('ringing', 'ongoing')
            AND (
                (caller_id = ? AND receiver_id = ?)
                OR
                (caller_id = ? AND receiver_id = ?)
            )
        """, (
            current_id,
            target_id,
            target_id,
            current_id
        ))

        db.commit()

        for call in active_calls:
            socketio.emit(
                "call_ended",
                {
                    "call_id": call["id"],
                    "reason": "ended"
                },
                room=user_room(
                    target_id
                    if current_id == call["caller_id"]
                    else current_id
                )
            )

        flash("User blocked.")

    except Exception:
        db.rollback()
        app.logger.exception("Block user failed")
        flash("Could not block this user.")

    finally:
        db.close()

    return redirect(url_for("home"))


# =====================================================
# PRIVATE CHAT
# =====================================================

@app.route("/chat")
def chat():
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    recipient_id = request.args.get("user_id", type=int)
    recipient_username = request.args.get("with", "").strip()

    db = get_db()

    try:
        users = get_friend_users(db, current_id)
        recipient = None
        messages = []

        if recipient_id:
            recipient = db.execute("""
                SELECT
                    id,
                    username,
                    uid,
                    display_name,
                    profile_picture
                FROM users
                WHERE id = ?
                AND id != ?
            """, (
                recipient_id,
                current_id
            )).fetchone()

        elif recipient_username:
            matches = db.execute("""
                SELECT
                    id,
                    username,
                    uid,
                    display_name,
                    profile_picture
                FROM users
                WHERE username = ? COLLATE NOCASE
                AND id != ?
                LIMIT 2
            """, (
                recipient_username,
                current_id
            )).fetchall()

            if len(matches) == 1:
                recipient = matches[0]

            elif len(matches) > 1:
                flash(
                    "More than one account uses that username. "
                    "Search by ChatUp ID and choose the correct account."
                )
                return redirect(url_for("add_friends"))

        if recipient and not are_friends(
            db,
            current_id,
            recipient["id"]
        ):
            recipient = None

        if recipient:
            messages = db.execute("""
                SELECT
                    m.*,
                    u.username AS sender_username,
                    u.display_name AS sender_display_name,
                    a.id AS attachment_id,

                    CASE
                        WHEN m.deleted_for_everyone = 1
                        THEN NULL
                        ELSE a.filename
                    END AS attachment_filename,

                    CASE
                        WHEN m.deleted_for_everyone = 1
                        THEN NULL
                        ELSE a.media_type
                    END AS attachment_type,

                    COALESCE(a.view_once, 0) AS view_once,
                    a.viewed_at AS viewed_at

                FROM messages m

                JOIN users u
                    ON u.id = m.sender_id

                LEFT JOIN message_attachments a
                    ON a.message_id = m.id

                WHERE (
                    (m.sender_id = ? AND m.receiver_id = ?)
                    OR
                    (m.sender_id = ? AND m.receiver_id = ?)
                )

                AND NOT EXISTS (
                    SELECT 1
                    FROM message_deletions d
                    WHERE d.message_id = m.id
                    AND d.user_id = ?
                )

                ORDER BY m.created_at, m.id
            """, (
                current_id,
                recipient["id"],
                recipient["id"],
                current_id,
                current_id
            )).fetchall()

    finally:
        db.close()

    if (recipient_username or recipient_id) and not recipient:
        flash(
            "This account is unavailable. "
            "You must be accepted friends to chat."
        )
        return redirect(url_for("home"))

    user_settings = get_user_settings(current_id)

    return render_template(
        "chat.html",
        username=session["username"],
        users=users,
        recipient=recipient,
        messages=messages,
        settings=user_settings
    )


# =====================================================
# SEND TEXT MESSAGE
# =====================================================

@app.route("/send-message", methods=["POST"])
def send_message():
    if not logged_in():
        return redirect(url_for("login"))

    recipient_id = request.form.get("recipient_id", type=int)
    recipient_username = request.form.get("recipient", "").strip()
    message = request.form.get("message", "").strip()

    recipient = get_private_recipient(
        user_id=recipient_id,
        username=recipient_username if not recipient_id else None
    )

    if not recipient:
        flash("You can only message accepted friends.")
        return redirect(url_for("home"))

    if not message or len(message) > 2000:
        flash("Enter a message of up to 2000 characters.")
        return redirect(chat_url(recipient["id"]))

    db = get_db()

    try:
        if not are_friends(
            db,
            session["user_id"],
            recipient["id"]
        ):
            flash("You can only message accepted friends.")
            return redirect(url_for("home"))

        db.execute("""
            INSERT INTO messages
            (sender_id, receiver_id, message)
            VALUES (?, ?, ?)
        """, (
            session["user_id"],
            recipient["id"],
            message
        ))

        db.commit()

    except Exception:
        db.rollback()
        app.logger.exception("Message sending failed")
        flash("Could not send message.")

    finally:
        db.close()

    return redirect(chat_url(recipient["id"]))


# =====================================================
# SEND CHAT ATTACHMENTS
# =====================================================

@app.route("/send-media", methods=["POST"])
def send_media():
    if not logged_in():
        return redirect(url_for("login"))

    recipient_id = request.form.get("recipient_id", type=int)
    recipient_username = request.form.get("recipient", "").strip()
    message = request.form.get("message", "").strip()

    recipient = get_private_recipient(
        user_id=recipient_id,
        username=recipient_username if not recipient_id else None
    )

    if not recipient:
        flash("You can only send attachments to accepted friends.")
        return redirect(url_for("home"))

    if len(message) > 2000:
        flash("Message is too long.")
        return redirect(chat_url(recipient["id"]))

    uploads = [
        ("picture", IMAGE_FOLDER, ALLOWED_IMAGE, "image"),
        ("voice", VOICE_FOLDER, ALLOWED_AUDIO, "audio"),
        ("document", DOCUMENT_FOLDER, ALLOWED_DOCUMENT, "document"),
        ("video", VIDEO_FOLDER, ALLOWED_VIDEO, "video")
    ]

    selected = []

    for field_name, folder, allowed, media_type in uploads:
        uploaded_file = request.files.get(field_name)

        if uploaded_file and uploaded_file.filename:
            selected.append((
                uploaded_file,
                folder,
                allowed,
                media_type
            ))

    if len(selected) != 1:
        flash("Choose one attachment at a time.")
        return redirect(chat_url(recipient["id"]))

    upload, folder, allowed, media_type = selected[0]

    view_once = (
        request.form.get("view_once") == "on"
        and media_type in ("image", "video")
    )

    filename = save_upload(upload, folder, allowed)

    if not filename:
        flash("Unsupported file type or empty file.")
        return redirect(chat_url(recipient["id"]))

    db = get_db()

    try:
        if not are_friends(
            db,
            session["user_id"],
            recipient["id"]
        ):
            delete_upload(folder, filename)
            flash("You can only send attachments to accepted friends.")
            return redirect(url_for("home"))

        cursor = db.execute("""
            INSERT INTO messages
            (sender_id, receiver_id, message)
            VALUES (?, ?, ?)
        """, (
            session["user_id"],
            recipient["id"],
            message
        ))

        db.execute("""
            INSERT INTO message_attachments
            (message_id, filename, media_type, view_once)
            VALUES (?, ?, ?, ?)
        """, (
            cursor.lastrowid,
            filename,
            media_type,
            int(view_once)
        ))

        db.commit()
        flash("Attachment sent!")

    except Exception:
        db.rollback()
        delete_upload(folder, filename)
        app.logger.exception("Attachment sending failed")
        flash("Could not send attachment.")

    finally:
        db.close()

    return redirect(chat_url(recipient["id"]))


# =====================================================
# DELETE MESSAGE
# =====================================================

@app.route("/delete-message/<int:message_id>", methods=["POST"])
def delete_message(message_id):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    action = request.form.get("action", "me")
    recipient_id = request.form.get("recipient_id", type=int)

    if action not in ("me", "everyone"):
        flash("Invalid delete option.")
        return (
            redirect(chat_url(recipient_id))
            if recipient_id else redirect(url_for("home"))
        )

    db = get_db()

    try:
        message = db.execute("""
            SELECT id, sender_id, receiver_id
            FROM messages
            WHERE id = ?
        """, (message_id,)).fetchone()

        if not message:
            flash("Message not found.")
            return (
                redirect(chat_url(recipient_id))
                if recipient_id else redirect(url_for("home"))
            )

        if current_id not in (
            message["sender_id"],
            message["receiver_id"]
        ):
            flash("You cannot delete this message.")
            return redirect(url_for("home"))

        other_id = (
            message["receiver_id"]
            if current_id == message["sender_id"]
            else message["sender_id"]
        )

        if not are_friends(db, current_id, other_id):
            flash("This chat is unavailable.")
            return redirect(url_for("home"))

        if action == "me":
            db.execute("""
                INSERT OR IGNORE INTO message_deletions
                (message_id, user_id)
                VALUES (?, ?)
            """, (
                message_id,
                current_id
            ))

            db.commit()
            flash("Message deleted for you.")

        else:
            if current_id != message["sender_id"]:
                flash("Only the sender can delete for everyone.")
                return redirect(chat_url(other_id))

            db.execute("""
                UPDATE messages
                SET deleted_for_everyone = 1,
                    message = 'This message was deleted'
                WHERE id = ?
            """, (message_id,))

            db.commit()
            flash("Message deleted for everyone.")

        return redirect(chat_url(other_id))

    except Exception:
        db.rollback()
        app.logger.exception("Message deletion failed")
        flash("Could not delete this message.")

    finally:
        db.close()

    return (
        redirect(chat_url(recipient_id))
        if recipient_id
        else redirect(url_for("home"))
    )


# =====================================================
# VIEW / DOWNLOAD NORMAL CHAT FILES
# =====================================================

@app.route("/uploads/<media_type>/<filename>")
def view_upload(media_type, filename):
    if not logged_in():
        return redirect(url_for("login"))

    folders = {
        "images": (IMAGE_FOLDER, "image"),
        "voices": (VOICE_FOLDER, "audio"),
        "documents": (DOCUMENT_FOLDER, "document"),
        "videos": (VIDEO_FOLDER, "video")
    }

    if media_type not in folders:
        abort(404)

    folder, expected_type = folders[media_type]
    current_id = session["user_id"]
    db = get_db()

    try:
        attachment = db.execute("""
            SELECT
                a.id,
                a.filename,
                a.media_type,
                m.sender_id,
                m.receiver_id
            FROM message_attachments a
            JOIN messages m ON m.id = a.message_id

            WHERE a.filename = ?
            AND a.media_type = ?
            AND COALESCE(a.view_once, 0) = 0
            AND COALESCE(m.deleted_for_everyone, 0) = 0

            AND (
                (m.sender_id = ? AND m.receiver_id = ?)
                OR
                (m.sender_id = ? AND m.receiver_id = ?)
            )

            AND NOT EXISTS (
                SELECT 1
                FROM message_deletions d
                WHERE d.message_id = m.id
                AND d.user_id = ?
            )
        """, (
            filename,
            expected_type,
            current_id,
            current_id,
            current_id,
            current_id,
            current_id
        )).fetchone()

        if not attachment:
            abort(404)

        other_id = (
            attachment["receiver_id"]
            if current_id == attachment["sender_id"]
            else attachment["sender_id"]
        )

        if not are_friends(db, current_id, other_id):
            abort(404)

        file_path = os.path.join(
            folder,
            attachment["filename"]
        )

        if not os.path.isfile(file_path):
            abort(404)

    finally:
        db.close()

    response = send_from_directory(
        folder,
        filename,
        as_attachment=(expected_type == "document")
    )

    response.headers["Cache-Control"] = "private, no-store"

    return response


# =====================================================
# VIEW ONCE MEDIA
# =====================================================

@app.route("/view-once/<int:attachment_id>")
def view_once_media(attachment_id):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    db = get_db()

    try:
        db.execute("BEGIN IMMEDIATE")

        attachment = db.execute("""
            SELECT
                a.id,
                a.filename,
                a.media_type,
                a.view_once,
                a.viewed_at,
                m.sender_id,
                m.receiver_id,
                m.deleted_for_everyone,
                m.id AS message_id
            FROM message_attachments a
            JOIN messages m ON m.id = a.message_id
            WHERE a.id = ?
        """, (attachment_id,)).fetchone()

        if not attachment:
            db.rollback()
            return "Media not found.", 404

        if attachment["receiver_id"] != current_id:
            db.rollback()
            return "This media is not available to you.", 403

        if not are_friends(
            db,
            current_id,
            attachment["sender_id"]
        ):
            db.rollback()
            return "This media is not available.", 404

        if attachment["media_type"] not in ("image", "video"):
            db.rollback()
            return "Unsupported media type.", 404

        if not attachment["view_once"]:
            db.rollback()
            return "This is not View Once media.", 404

        if attachment["deleted_for_everyone"]:
            db.rollback()
            return "This message was deleted.", 404

        deleted_for_user = db.execute("""
            SELECT id
            FROM message_deletions
            WHERE message_id = ?
            AND user_id = ?
        """, (
            attachment["message_id"],
            current_id
        )).fetchone()

        if deleted_for_user:
            db.rollback()
            return "This media is not available.", 404

        if attachment["viewed_at"] is not None:
            db.rollback()
            return "This View Once media has already been opened.", 410

        folder = (
            IMAGE_FOLDER
            if attachment["media_type"] == "image"
            else VIDEO_FOLDER
        )

        path = os.path.join(
            folder,
            attachment["filename"]
        )

        if not os.path.isfile(path):
            db.rollback()
            return "Media file not found.", 404

        update = db.execute("""
            UPDATE message_attachments
            SET viewed_at = CURRENT_TIMESTAMP
            WHERE id = ?
            AND view_once = 1
            AND viewed_at IS NULL
        """, (attachment_id,))

        if update.rowcount != 1:
            db.rollback()
            return "This View Once media has already been opened.", 410

        filename = attachment["filename"]
        db.commit()

    except Exception:
        db.rollback()
        app.logger.exception("View Once opening failed")
        return "Could not open this media.", 500

    finally:
        db.close()

    response = send_from_directory(folder, filename)
    response.headers["Cache-Control"] = "private, no-store"
    return response


# =====================================================
# STATUS UPDATES PAGE
# =====================================================

@app.route("/status")
def status():
    if not logged_in():
        return redirect(url_for("login"))

    db = get_db()
    current_id = session["user_id"]

    try:
        expired = db.execute("""
            SELECT filename
            FROM statuses
            WHERE datetime(expires_at) <= datetime('now')
            AND filename IS NOT NULL
        """).fetchall()

        db.execute("""
            DELETE FROM statuses
            WHERE datetime(expires_at) <= datetime('now')
        """)

        db.commit()

        for item in expired:
            delete_upload(STATUS_FOLDER, item["filename"])

        statuses = db.execute("""
            SELECT
                statuses.*,
                users.username,
                users.display_name,
                users.profile_picture
            FROM statuses
            JOIN users ON users.id = statuses.user_id

            WHERE datetime(statuses.expires_at) > datetime('now')

            AND (
                statuses.user_id = ?
                OR statuses.user_id IN (
                    SELECT CASE
                        WHEN user1_id = ? THEN user2_id
                        ELSE user1_id
                    END
                    FROM friends
                    WHERE user1_id = ? OR user2_id = ?
                )
            )

            AND NOT EXISTS (
                SELECT 1
                FROM blocked_users b
                WHERE
                    (b.blocker_id = ? AND b.blocked_id = statuses.user_id)
                    OR
                    (b.blocker_id = statuses.user_id AND b.blocked_id = ?)
            )

            ORDER BY statuses.created_at DESC
        """, (
            current_id,
            current_id,
            current_id,
            current_id,
            current_id,
            current_id
        )).fetchall()

    finally:
        db.close()

    return render_template(
        "status.html",
        statuses=statuses,
        username=session["username"]
    )


# =====================================================
# CREATE STATUS
# =====================================================

@app.route("/create-status", methods=["POST"])
def create_status():
    if not logged_in():
        return redirect(url_for("login"))

    text_content = request.form.get(
        "text_content", ""
    ).strip()

    if len(text_content) > 700:
        flash("Status text is too long.")
        return redirect(url_for("status"))

    upload = request.files.get("status_file")
    has_file = bool(upload and upload.filename)

    filename = None
    media_type = "text"

    if has_file:
        extension = os.path.splitext(
            secure_filename(upload.filename)
        )[1].lower().lstrip(".")

        if extension in ALLOWED_IMAGE:
            media_type = "image"
            allowed = ALLOWED_IMAGE

        elif extension in ALLOWED_VIDEO:
            media_type = "video"
            allowed = ALLOWED_VIDEO

        else:
            flash("Choose a supported photo or video.")
            return redirect(url_for("status"))

        filename = save_upload(
            upload,
            STATUS_FOLDER,
            allowed
        )

        if not filename:
            flash("Could not upload this file.")
            return redirect(url_for("status"))

    if not text_content and not filename:
        flash("Write something or choose a photo/video.")
        return redirect(url_for("status"))

    db = get_db()

    try:
        db.execute("""
            INSERT INTO statuses
            (user_id, filename, text_content, media_type, expires_at)
            VALUES (?, ?, ?, ?, datetime('now', '+24 hours'))
        """, (
            session["user_id"],
            filename,
            text_content,
            media_type
        ))

        db.commit()
        flash("Your status has been shared!")

    except Exception:
        db.rollback()
        delete_upload(STATUS_FOLDER, filename)
        app.logger.exception("Status creation failed")
        flash("Could not create your status.")

    finally:
        db.close()

    return redirect(url_for("status"))


# =====================================================
# VIEW STATUS MEDIA
# =====================================================

@app.route("/status-uploads/<filename>")
def status_upload(filename):
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    db = get_db()

    try:
        status_file = db.execute("""
            SELECT id, user_id
            FROM statuses
            WHERE filename = ?
            AND datetime(expires_at) > datetime('now')

            AND (
                user_id = ?
                OR user_id IN (
                    SELECT CASE
                        WHEN user1_id = ? THEN user2_id
                        ELSE user1_id
                    END
                    FROM friends
                    WHERE user1_id = ? OR user2_id = ?
                )
            )

            AND NOT EXISTS (
                SELECT 1
                FROM blocked_users b
                WHERE
                    (b.blocker_id = ? AND b.blocked_id = statuses.user_id)
                    OR
                    (b.blocker_id = statuses.user_id AND b.blocked_id = ?)
            )
        """, (
            filename,
            current_id,
            current_id,
            current_id,
            current_id,
            current_id,
            current_id
        )).fetchone()

        if not status_file:
            return "Status not found or unavailable.", 404

    finally:
        db.close()

    return send_from_directory(STATUS_FOLDER, filename)


# =====================================================
# CALL SELECTOR
# =====================================================

@app.route("/call/select")
def call_select():
    if not logged_in():
        return redirect(url_for("login"))

    call_type = (
        request.args.get("call_type")
        or request.args.get("type")
        or "voice"
    )

    if call_type not in ("voice", "video"):
        call_type = "voice"

    db = get_db()

    try:
        friends = get_friend_users(
            db,
            session["user_id"]
        )

    finally:
        db.close()

    return render_template(
        "call_select.html",
        friends=friends,
        call_type=call_type
    )


# =====================================================
# CALLS HISTORY PAGE
# =====================================================

@app.route("/calls")
def calls():
    if not logged_in():
        return redirect(url_for("login"))

    current_id = session["user_id"]
    db = get_db()

    try:
        expire_ringing_calls(db)
        db.commit()

        call_history = db.execute("""
            SELECT
                c.*,

                CASE
                    WHEN c.caller_id = ? THEN receiver.username
                    ELSE caller.username
                END AS other_username,

                CASE
                    WHEN c.caller_id = ? THEN receiver.username
                    ELSE caller.username
                END AS username,

                CASE
                    WHEN c.caller_id = ? THEN 'outgoing'
                    ELSE 'incoming'
                END AS direction

            FROM calls c

            JOIN users caller
                ON caller.id = c.caller_id

            JOIN users receiver
                ON receiver.id = c.receiver_id

            WHERE c.caller_id = ?
            OR c.receiver_id = ?

            ORDER BY c.id DESC
        """, (
            current_id,
            current_id,
            current_id,
            current_id,
            current_id
        )).fetchall()

    finally:
        db.close()

    return render_template(
        "calls.html",
        calls=call_history,
        username=session["username"]
    )


# =====================================================
# PRIVACY SETTINGS
# =====================================================

@app.route("/privacy", methods=["GET", "POST"])
def privacy():
    if not logged_in():
        return redirect(url_for("login"))

    db = get_db()

    try:
        if request.method == "POST":
            enabled = (
                1 if request.form.get(
                    "phone_search_enabled"
                ) == "1" else 0
            )

            db.execute("""
                UPDATE users
                SET phone_search_enabled = ?
                WHERE id = ?
            """, (
                enabled,
                session["user_id"]
            ))

            db.commit()
            flash("Privacy settings saved.")

        user = db.execute("""
            SELECT phone_search_enabled
            FROM users
            WHERE id = ?
        """, (session["user_id"],)).fetchone()

    finally:
        db.close()

    return render_template(
        "privacy.html",
        user=user
    )


# =====================================================
# LOGOUT
# =====================================================

@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("home"))


# =====================================================
# FILE SIZE ERROR
# =====================================================

@app.errorhandler(413)
def too_large(error):
    flash("File is too large. Maximum upload size is 50 MB.")

    if logged_in():
        return redirect(url_for("home"))

    return redirect(url_for("login"))


# =====================================================
# RUN APP
# =====================================================

if __name__ == "__main__":
    socketio.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False
    )
