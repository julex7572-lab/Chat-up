
import sqlite3
import secrets

DATABASE = "chatup.db"


def get_db():
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def add_column_if_missing(cursor, table, column, definition):
    columns = {
        row["name"]
        for row in cursor.execute(
            f"PRAGMA table_info({table})"
        ).fetchall()
    }

    if column not in columns:
        cursor.execute(
            f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
        )


def username_has_unique_constraint(cursor):
    indexes = cursor.execute(
        "PRAGMA index_list(users)"
    ).fetchall()

    for index in indexes:
        if not index["unique"]:
            continue

        index_name = index["name"].replace('"', '""')
        columns = cursor.execute(
            f'PRAGMA index_info("{index_name}")'
        ).fetchall()

        if any(column["name"] == "username" for column in columns):
            return True

    return False


def rebuild_users_without_unique_username(cursor):
    cursor.execute("""
        CREATE TABLE users_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            phone TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            uid TEXT,
            phone_search_enabled INTEGER NOT NULL DEFAULT 1,
            display_name TEXT NOT NULL DEFAULT '',
            bio TEXT NOT NULL DEFAULT '',
            profile_picture TEXT
        )
    """)

    cursor.execute("""
        INSERT INTO users_new (
            id, username, email, phone, password,
            created_at, uid, phone_search_enabled,
            display_name, bio, profile_picture
        )
        SELECT
            id, username, email, phone, password,
            created_at, uid, phone_search_enabled,
            display_name, bio, profile_picture
        FROM users
    """)

    cursor.execute("DROP TABLE users")
    cursor.execute("ALTER TABLE users_new RENAME TO users")


def create_tables():
    connection = get_db()
    connection.execute("PRAGMA foreign_keys = OFF")

    try:
        cursor = connection.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                phone TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        add_column_if_missing(cursor, "users", "uid", "TEXT")
        add_column_if_missing(
            cursor, "users", "phone_search_enabled",
            "INTEGER NOT NULL DEFAULT 1"
        )
        add_column_if_missing(
            cursor, "users", "display_name",
            "TEXT NOT NULL DEFAULT ''"
        )
        add_column_if_missing(
            cursor, "users", "bio",
            "TEXT NOT NULL DEFAULT ''"
        )
        add_column_if_missing(
            cursor, "users", "profile_picture", "TEXT"
        )

        if username_has_unique_constraint(cursor):
            rebuild_users_without_unique_username(cursor)

        existing_users = cursor.execute("""
            SELECT id FROM users
            WHERE uid IS NULL OR uid = ''
        """).fetchall()

        for user in existing_users:
            while True:
                uid = "CU" + secrets.token_hex(6).upper()
                exists = cursor.execute("""
                    SELECT id FROM users WHERE uid = ?
                """, (uid,)).fetchone()

                if not exists:
                    break

            cursor.execute("""
                UPDATE users SET uid = ? WHERE id = ?
            """, (uid, user["id"]))

        cursor.execute("""
            UPDATE users
            SET display_name = username
            WHERE display_name IS NULL OR display_name = ''
        """)

        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_users_uid ON users(uid)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_users_username
            ON users(username COLLATE NOCASE)
        """)

        cursor.execute("DROP TRIGGER IF EXISTS limit_username_insert")

        cursor.execute("""
            CREATE TRIGGER limit_username_insert
            BEFORE INSERT ON users
            WHEN (
                SELECT COUNT(*) FROM users
                WHERE username = NEW.username COLLATE NOCASE
            ) >= 5
            BEGIN
                SELECT RAISE(
                    ABORT,
                    'This username is already used by five accounts'
                );
            END
        """)

        cursor.execute("DROP TRIGGER IF EXISTS limit_username_update")

        cursor.execute("""
            CREATE TRIGGER limit_username_update
            BEFORE UPDATE OF username ON users
            WHEN (
                SELECT COUNT(*) FROM users
                WHERE username = NEW.username COLLATE NOCASE
                AND id != OLD.id
            ) >= 5
            BEGIN
                SELECT RAISE(
                    ABORT,
                    'This username is already used by five accounts'
                );
            END
        """)

        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS assign_chatup_uid
            AFTER INSERT ON users
            WHEN NEW.uid IS NULL OR NEW.uid = ''
            BEGIN
                UPDATE users
                SET uid = 'CU' || upper(hex(randomblob(6)))
                WHERE id = NEW.id;
            END
        """)

        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS assign_display_name
            AFTER INSERT ON users
            WHEN NEW.display_name IS NULL OR NEW.display_name = ''
            BEGIN
                UPDATE users
                SET display_name = NEW.username
                WHERE id = NEW.id;
            END
        """)

        # PRIVATE MESSAGES
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL,
                receiver_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(sender_id) REFERENCES users(id),
                FOREIGN KEY(receiver_id) REFERENCES users(id)
            )
        """)

        add_column_if_missing(
            cursor, "messages",
            "deleted_for_everyone",
            "INTEGER NOT NULL DEFAULT 0"
        )

        add_column_if_missing(
            cursor, "messages",
            "expires_at",
            "TIMESTAMP"
        )

        # CONVERSATION SETTINGS
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user1_id INTEGER NOT NULL,
                user2_id INTEGER NOT NULL,
                disappearing_seconds INTEGER NOT NULL DEFAULT 0,
                updated_by INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CHECK(user1_id < user2_id),
                UNIQUE(user1_id, user2_id),
                FOREIGN KEY(user1_id) REFERENCES users(id),
                FOREIGN KEY(user2_id) REFERENCES users(id),
                FOREIGN KEY(updated_by) REFERENCES users(id)
            )
        """)

        # VIDEOS
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                caption TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

        # MEDIA
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS media (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                media_type TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

        # MESSAGE ATTACHMENTS
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS message_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                media_type TEXT NOT NULL,
                view_once INTEGER DEFAULT 0,
                viewed_at TIMESTAMP,
                FOREIGN KEY(message_id) REFERENCES messages(id)
            )
        """)

        add_column_if_missing(
            cursor, "message_attachments",
            "view_once", "INTEGER NOT NULL DEFAULT 0"
        )

        add_column_if_missing(
            cursor, "message_attachments",
            "viewed_at", "TIMESTAMP"
        )

        # DELETE FOR ME
        cursor.execute("""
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

        # STATUS UPDATES
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS statuses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                filename TEXT,
                text_content TEXT DEFAULT '',
                media_type TEXT DEFAULT 'text',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

        # FRIEND REQUESTS
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS friend_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL,
                receiver_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CHECK(sender_id != receiver_id),
                UNIQUE(sender_id, receiver_id),
                FOREIGN KEY(sender_id) REFERENCES users(id),
                FOREIGN KEY(receiver_id) REFERENCES users(id)
            )
        """)

        # ACCEPTED FRIENDSHIPS
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS friends (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user1_id INTEGER NOT NULL,
                user2_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CHECK(user1_id < user2_id),
                UNIQUE(user1_id, user2_id),
                FOREIGN KEY(user1_id) REFERENCES users(id),
                FOREIGN KEY(user2_id) REFERENCES users(id)
            )
        """)

        # BLOCKED USERS
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS blocked_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                blocker_id INTEGER NOT NULL,
                blocked_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CHECK(blocker_id != blocked_id),
                UNIQUE(blocker_id, blocked_id),
                FOREIGN KEY(blocker_id) REFERENCES users(id),
                FOREIGN KEY(blocked_id) REFERENCES users(id)
            )
        """)

        # GROUPS
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS groups_table (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                created_by INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(created_by) REFERENCES users(id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS group_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                role TEXT DEFAULT 'member',
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(group_id, user_id),
                FOREIGN KEY(group_id) REFERENCES groups_table(id),
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS group_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                message TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(group_id) REFERENCES groups_table(id),
                FOREIGN KEY(sender_id) REFERENCES users(id)
            )
        """)

        # CHANNELS
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                owner_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(owner_id) REFERENCES users(id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS channel_followers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                followed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(channel_id, user_id),
                FOREIGN KEY(channel_id) REFERENCES channels(id),
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS channel_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                message TEXT DEFAULT '',
                filename TEXT,
                media_type TEXT DEFAULT 'text',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(channel_id) REFERENCES channels(id)
            )
        """)

        # CALL HISTORY
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                caller_id INTEGER NOT NULL,
                receiver_id INTEGER NOT NULL,
                call_type TEXT NOT NULL,
                status TEXT DEFAULT 'missed',
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ended_at TIMESTAMP,
                FOREIGN KEY(caller_id) REFERENCES users(id),
                FOREIGN KEY(receiver_id) REFERENCES users(id)
            )
        """)

        # INDEXES
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_friend_requests_receiver
            ON friend_requests(receiver_id, status)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_friends_user1 ON friends(user1_id)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_friends_user2 ON friends(user2_id)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_blocked_users_blocker
            ON blocked_users(blocker_id)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_attachments_message
            ON message_attachments(message_id)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_message_deletions_user
            ON message_deletions(user_id, message_id)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_messages_expires_at
            ON messages(expires_at)
        """)

        connection.commit()

        connection.execute("PRAGMA foreign_keys = ON")
        violations = connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()

        if violations:
            raise sqlite3.IntegrityError(
                "Foreign key check failed. Existing data needs inspection."
            )

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


if __name__ == "__main__":
    create_tables()
    print("ChatUp database upgraded successfully!")
