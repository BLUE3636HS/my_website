"""起動時のSQLiteスキーマ作成・更新（テーブル作成、列追加、データ移行）。

main.py から `initialize_database(...)` を1回呼ぶ。内容は分割前の main.py の起動時処理と同じ。
"""
import csv
import datetime
import sqlite3
from pathlib import Path

from announcements import initialize_announcements
from admin_management import migrate_admin_database
from mentor_inquiries import initialize_mentor_inquiry_tables
from mentor_reservations import initialize_mentor_tables
from notifications import initialize_notification_tables
from school_features import seed_school_feature_settings
from school_registration import initialize_school_registration, initialize_student_account_fields, initialize_teacher_roles
from student_custom_fields import initialize_custom_fields
from tekne_chat import initialize_tekne_chat

BASE_DIR = Path(__file__).resolve().parent
JST = datetime.timezone(datetime.timedelta(hours=9))


def initialize_equipment_catalog(db, catalog_path=None):
    db.execute("""CREATE TABLE IF NOT EXISTS equipment_catalog (
        id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL,
        image TEXT NOT NULL,
        content TEXT NOT NULL DEFAULT '',
        count INTEGER NOT NULL CHECK(count > 0),
        usage_type TEXT NOT NULL CHECK(usage_type IN ('takeout', 'in_room'))
    )""")
    path = catalog_path or BASE_DIR / "csv" / "equipment-reservation.csv"
    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        migration_name = "equipment_catalog_csv_v1"
        if db.execute("SELECT 1 FROM schema_migration WHERE name=?", (migration_name,)).fetchone():
            return
        with open(path, "r", encoding="utf-8-sig", newline="") as equipment_csv:
            for row in csv.DictReader(equipment_csv):
                try:
                    count = int(row.get("count") or "")
                except (TypeError, ValueError):
                    continue
                equipment_id = (row.get("id") or "").strip()
                name = (row.get("name") or "").strip()
                usage_type = (row.get("usage_type") or "").strip()
                if not equipment_id or not name or count <= 0 or usage_type not in {"takeout", "in_room"}:
                    continue
                db.execute(
                    "INSERT OR IGNORE INTO equipment_catalog(id,name,image,content,count,usage_type) VALUES(?,?,?,?,?,?)",
                    (equipment_id, name, (row.get("image") or "").strip(), (row.get("content") or "").strip(), count, usage_type)
                )
        db.execute(
            "INSERT INTO schema_migration(name, applied_at) VALUES (?, ?)",
            (migration_name, datetime.datetime.now(JST).isoformat())
        )


def initialize_reservation_schedule(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS reservation_available_slot (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        admin_id TEXT NOT NULL,
        day TEXT NOT NULL,
        start_time TEXT NOT NULL,
        end_time TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (admin_id, day, start_time)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_reservation_available_slot_day_time ON reservation_available_slot(day, start_time)")
    migration_name = "reservation_schedule_single_owner_v1"
    if db.execute("SELECT 1 FROM schema_migration WHERE name = ?", (migration_name,)).fetchone() is None:
        with db:
            # Keep every existing date/time slot, but collapse per-admin duplicates
            # into one workshop-wide schedule owned by the first active super admin.
            schedule_owner = db.execute(
                "SELECT id FROM admin WHERE role='super_admin' AND deleted_at IS NULL ORDER BY id LIMIT 1"
            ).fetchone()
            owner_id = schedule_owner[0] if schedule_owner else "system"
            db.execute("""
            DELETE FROM reservation_available_slot
            WHERE id NOT IN (
                SELECT MIN(id) FROM reservation_available_slot GROUP BY day, start_time
            )
            """)
            db.execute("UPDATE reservation_available_slot SET admin_id=?", (owner_id,))
            db.execute("INSERT INTO schema_migration(name, applied_at) VALUES (?, ?)",
                       (migration_name, datetime.datetime.now(JST).isoformat()))


def initialize_database(conn, cursor, database_path):
    """アプリ起動時に1回だけ呼ぶ。conn/cursor は main.py が開いた共有接続。"""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS study (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            introduce TEXT NOT NULL,
            filename TEXT NOT NULL,
            pdfpath TEXT NOT NULL,
            userid TEXT NOT NULL,
            time TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS student (
            id TEXT NOT NULL,
            pwd TEXT NOT NULL,
            school TEXT NOT NULL
        )
    """)
    initialize_student_account_fields(conn)
    student_columns = {row[1] for row in conn.execute("PRAGMA table_info(student)").fetchall()}
    if "last_access_at" not in student_columns:
        conn.execute("ALTER TABLE student ADD COLUMN last_access_at TEXT")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS teacher (
            id TEXT NOT NULL,
            pwd TEXT NOT NULL,
            school TEXT NOT NULL
        )
    """)
    initialize_teacher_roles(conn)
    teacher_columns = {row[1] for row in conn.execute("PRAGMA table_info(teacher)").fetchall()}
    if "last_access_at" not in teacher_columns:
        conn.execute("ALTER TABLE teacher ADD COLUMN last_access_at TEXT")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS admin (
            id TEXT PRIMARY KEY NOT NULL,
            pwd TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS reservation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            userid TEXT NOT NULL,
            day TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            purpose TEXT NOT NULL
        )
    """)
    student_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(student)").fetchall()
    }
    if "profile_image" not in student_columns:
        cursor.execute("ALTER TABLE student ADD COLUMN profile_image TEXT")
    reservation_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(reservation)").fetchall()
    }
    if "equipment" in reservation_columns:
        conn.commit()
        with conn:
            original_count = conn.execute("SELECT COUNT(*) FROM reservation").fetchone()[0]
            conn.execute("DROP TABLE IF EXISTS reservation_without_equipment")
            conn.execute("""
                CREATE TABLE reservation_without_equipment (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    userid TEXT NOT NULL,
                    day TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    purpose TEXT NOT NULL
                )
            """)
            conn.execute("""
                INSERT INTO reservation_without_equipment
                    (id, userid, day, start_time, end_time, purpose)
                SELECT id, userid, day, start_time, end_time, purpose
                FROM reservation
            """)
            migrated_count = conn.execute(
                "SELECT COUNT(*) FROM reservation_without_equipment"
            ).fetchone()[0]
            if migrated_count != original_count:
                raise RuntimeError("工作室予約データの移行件数が一致しません。")
            conn.execute("DROP TABLE reservation")
            conn.execute("ALTER TABLE reservation_without_equipment RENAME TO reservation")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS schema_migration (
            name TEXT PRIMARY KEY NOT NULL,
            applied_at TEXT NOT NULL
        )
    """)
    reservation_capacity_migration = "reservation_capacity_v1"
    if cursor.execute(
        "SELECT 1 FROM schema_migration WHERE name = ?",
        (reservation_capacity_migration,)
    ).fetchone() is None:
        with conn:
            current_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(reservation)").fetchall()
            }
            reservation_additions = {
                "status": "TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'cancelled'))",
                "created_at": "TEXT NOT NULL DEFAULT ''",
                "cancelled_at": "TEXT",
                "cancelled_by_type": "TEXT",
                "cancelled_by_id": "TEXT"
            }
            for column_name, definition in reservation_additions.items():
                if column_name not in current_columns:
                    conn.execute(
                        f"ALTER TABLE reservation ADD COLUMN {column_name} {definition}"
                    )
            conn.execute("DELETE FROM reservation")
            conn.execute(
                "INSERT INTO schema_migration (name, applied_at) VALUES (?, ?)",
                (reservation_capacity_migration, datetime.datetime.now(JST).isoformat())
            )
    reservation_people_migration = "reservation_people_count_v1"
    if cursor.execute(
        "SELECT 1 FROM schema_migration WHERE name = ?",
        (reservation_people_migration,)
    ).fetchone() is None:
        with conn:
            current_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(reservation)").fetchall()
            }
            if "people_count" not in current_columns:
                conn.execute(
                    "ALTER TABLE reservation ADD COLUMN people_count TEXT NOT NULL DEFAULT '1'"
                )
            conn.execute(
                "UPDATE reservation SET people_count = '1' WHERE people_count IS NULL OR CAST(people_count AS INTEGER) < 1"
            )
            conn.execute(
                "INSERT INTO schema_migration (name, applied_at) VALUES (?, ?)",
                (reservation_people_migration, datetime.datetime.now(JST).isoformat())
            )
    initialize_school_registration(conn)
    initialize_custom_fields(conn)
    initialize_tekne_chat(conn)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_reservation_day_status_time
        ON reservation(day, status, start_time, end_time)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS equipment_reservation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            userid TEXT NOT NULL, equipment TEXT NOT NULL,
            start_day TEXT NOT NULL, end_day TEXT NOT NULL,
            quantity INTEGER NOT NULL, purpose TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            equipment_id TEXT,
            returned INTEGER NOT NULL DEFAULT 0
        )
    """)
    equipment_reservation_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(equipment_reservation)").fetchall()
    }
    if "equipment_id" not in equipment_reservation_columns:
        cursor.execute("ALTER TABLE equipment_reservation ADD COLUMN equipment_id TEXT")
    if "returned" not in equipment_reservation_columns:
        cursor.execute(
            "ALTER TABLE equipment_reservation "
            "ADD COLUMN returned INTEGER NOT NULL DEFAULT 0"
        )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS equipment_room_reservation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            userid TEXT NOT NULL,
            equipment_id TEXT NOT NULL,
            equipment TEXT NOT NULL,
            use_day TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            purpose TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            returned INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.commit()
    initialize_equipment_catalog(conn)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS community_post (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            parent_id INTEGER,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            deleted_at TEXT,
            FOREIGN KEY (parent_id) REFERENCES community_post(id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS community_like (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            user_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (post_id, user_id),
            FOREIGN KEY (post_id) REFERENCES community_post(id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_community_post_parent_id ON community_post(parent_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_community_post_created_id ON community_post(created_at, id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_community_like_post_id ON community_like(post_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_community_like_user_id ON community_like(user_id)"
    )
    equipment_room_reservation_columns = {
        row[1] for row in cursor.execute(
            "PRAGMA table_info(equipment_room_reservation)"
        ).fetchall()
    }
    if "returned" not in equipment_room_reservation_columns:
        cursor.execute(
            "ALTER TABLE equipment_room_reservation "
            "ADD COLUMN returned INTEGER NOT NULL DEFAULT 0"
        )
    initialize_notification_tables(conn)
    initialize_mentor_tables(conn)
    initialize_mentor_inquiry_tables(conn)
    conn.commit()
    migrate_admin_database(database_path)
    initialize_reservation_schedule(conn)
    seed_school_feature_settings(database_path)
    initialize_announcements(conn)
