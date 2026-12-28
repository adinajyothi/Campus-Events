"""SQLite database schema, connection management, and sample data seeding for Campus Events."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from werkzeug.security import generate_password_hash

IST_TZ = ZoneInfo("Asia/Kolkata")

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "campus_events.db"


def get_db_path(db_path: str | Path | None = None) -> Path:
    """Resolve the active SQLite database path."""
    if db_path:
        return Path(db_path)
    env_path = os.environ.get("CAMPUS_DB_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_DB_PATH


def get_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Create a SQLite connection with row factory and foreign keys enabled."""
    resolved_path = get_db_path(db_path)
    resolved_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(resolved_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: str | Path | None = None) -> None:
    """Create all database tables and indexes if they do not exist."""
    conn = get_connection(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'manager', 'student')),
                department TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                start_date TEXT NOT NULL DEFAULT '',
                end_date TEXT NOT NULL DEFAULT '',
                start_time TEXT NOT NULL DEFAULT '',
                end_time TEXT NOT NULL DEFAULT '',
                venue TEXT NOT NULL,
                category TEXT NOT NULL CHECK(category IN ('Technical', 'Cultural', 'Sports')),
                capacity INTEGER NOT NULL CHECK(capacity > 0),
                image_path TEXT NOT NULL DEFAULT '/static/images/event-technical.png',
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected')),
                manager_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (manager_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS registrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                event_id INTEGER NOT NULL,
                ticket_id TEXT UNIQUE NOT NULL,
                registration_date TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                notes TEXT NOT NULL DEFAULT '',
                FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,
                UNIQUE(student_id, event_id)
            );

            CREATE TABLE IF NOT EXISTS attendance (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                registration_id INTEGER UNIQUE NOT NULL,
                attendance_status TEXT NOT NULL DEFAULT 'present' CHECK(attendance_status IN ('present', 'absent')),
                check_in_time TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                verified_by INTEGER,
                FOREIGN KEY (registration_id) REFERENCES registrations(id) ON DELETE CASCADE,
                FOREIGN KEY (verified_by) REFERENCES users(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS contact_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL,
                subject TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_events_category ON events(category);
            CREATE INDEX IF NOT EXISTS idx_events_status ON events(status);
            CREATE INDEX IF NOT EXISTS idx_registrations_ticket ON registrations(ticket_id);
            CREATE INDEX IF NOT EXISTS idx_registrations_event ON registrations(event_id);
            """
        )

        # Safe additive schema migration for event start/end date & time columns
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()
        }
        for col_name in ("start_date", "end_date", "start_time", "end_time"):
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE events ADD COLUMN {col_name} TEXT NOT NULL DEFAULT ''")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_start_date ON events(start_date);")

        # Backfill start_date, end_date, start_time, end_time for pre-existing events safely
        rows_to_migrate = conn.execute(
            """
            SELECT id, date, time, start_date, end_date, start_time, end_time
            FROM events
            WHERE start_date = '' OR end_date = '' OR start_time = '' OR end_time = ''
            """
        ).fetchall()
        for row in rows_to_migrate:
            s_date = row["start_date"].strip() or row["date"].strip()
            e_date = row["end_date"].strip() or s_date
            s_time = row["start_time"].strip() or normalize_time_to_24h(row["time"])
            e_time = row["end_time"].strip() or _default_end_time_24h(s_time)
            conn.execute(
                """
                UPDATE events
                SET start_date = ?, end_date = ?, start_time = ?, end_time = ?
                WHERE id = ?
                """,
                (s_date, e_date, s_time, e_time, row["id"]),
            )

        # Safe one-time migration for legacy seeded accounts/titles in existing DBs
        legacy_email_map = {
            "admin@unifest.edu": "admin@campus.edu",
            "priya.sharma@unifest.edu": "priya.sharma@campus.edu",
            "rohan.verma@unifest.edu": "rohan.verma@campus.edu",
            "ananya.iyer@unifest.edu": "ananya.iyer@campus.edu",
        }
        for old_email, new_email in legacy_email_map.items():
            old_row = conn.execute("SELECT id FROM users WHERE LOWER(email) = ?", (old_email,)).fetchone()
            new_row = conn.execute("SELECT id FROM users WHERE LOWER(email) = ?", (new_email,)).fetchone()
            if old_row and not new_row:
                conn.execute("UPDATE users SET email = ? WHERE id = ?", (new_email, old_row["id"]))

        conn.execute(
            "UPDATE events SET title = 'Campus Premier T10 Cricket Cup' WHERE title = 'UniFest Premier T10 Cricket Cup'"
        )
        conn.commit()
    finally:
        conn.close()


def normalize_time_to_24h(raw_time: str) -> str:
    """Parse varied human/HTML time strings into 'HH:MM' 24-hour format with safe fallback."""
    cleaned = re.sub(r"\s+", " ", (raw_time or "").strip().upper())
    if not cleaned:
        return "09:00"

    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%H:%M")
        except ValueError:
            continue

    if cleaned.isdigit():
        hour = int(cleaned)
        if 0 <= hour <= 23:
            return f"{hour:02d}:00"

    return "09:00"


def _default_end_time_24h(start_time_24h: str) -> str:
    """Compute a sensible +2 hour default end time on the same day."""
    try:
        dt = datetime.strptime(start_time_24h, "%H:%M") + timedelta(hours=2)
        if dt.day > 1:
            return "23:59"
        return dt.strftime("%H:%M")
    except ValueError:
        return "17:00"


def _generate_seed_ticket_id(event_id: int, student_id: int) -> str:
    """Create a readable unique ticket identifier."""
    token = secrets.token_hex(3).upper()
    return f"CE-2026-E{event_id:02d}S{student_id:02d}-{token}"


def seed_sample_data(
    db_path: str | Path | None = None,
    qr_generator: Callable[[str], str] | None = None,
) -> None:
    """Populate initial demo users, events, registrations, and attendance records."""
    conn = get_connection(db_path)
    try:
        existing_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if existing_users > 0:
            return

        now_ist = datetime.now(IST_TZ)
        now_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
        today = now_ist.date()

        def _d(offset_days: int) -> str:
            return (today + timedelta(days=offset_days)).strftime("%Y-%m-%d")

        # 1. Seed Users (Admin, Event Managers, Students)
        users_data = [
            ("Dr. Vikramaditya Rao", "admin@campus.edu", generate_password_hash("Admin@123"), "admin", "Dean of Student Affairs", "+91 98100 10001"),
            ("Priya Sharma", "priya.sharma@campus.edu", generate_password_hash("Manager@123"), "manager", "Computer Science & Engineering", "+91 98100 20001"),
            ("Rohan Verma", "rohan.verma@campus.edu", generate_password_hash("Manager@123"), "manager", "Cultural & Arts Council", "+91 98100 20002"),
            ("Ananya Iyer", "ananya.iyer@campus.edu", generate_password_hash("Manager@123"), "manager", "Athletics & Sports Board", "+91 98100 20003"),
            ("Aarav Mehta", "aarav@student.edu", generate_password_hash("Student@123"), "student", "B.Tech CSE - 3rd Year", "+91 98100 30001"),
            ("Diya Nair", "diya@student.edu", generate_password_hash("Student@123"), "student", "B.Tech ECE - 2nd Year", "+91 98100 30002"),
            ("Kabir Singh", "kabir@student.edu", generate_password_hash("Student@123"), "student", "BBA - 2nd Year", "+91 98100 30003"),
            ("Meera Kulkarni", "meera@student.edu", generate_password_hash("Student@123"), "student", "B.Des - 3rd Year", "+91 98100 30004"),
            ("Siddharth Joshi", "siddharth@student.edu", generate_password_hash("Student@123"), "student", "B.Tech ME - 4th Year", "+91 98100 30005"),
            ("Sanya Kapoor", "sanya@student.edu", generate_password_hash("Student@123"), "student", "BCA - 1st Year", "+91 98100 30006"),
        ]
        conn.executemany(
            """
            INSERT INTO users (name, email, password_hash, role, department, phone, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [(n, e, p, r, d, ph, now_str) for (n, e, p, r, d, ph) in users_data],
        )

        # Lookup user IDs by email
        user_ids = {
            row["email"]: row["id"]
            for row in conn.execute("SELECT id, email FROM users").fetchall()
        }

        priya_id = user_ids["priya.sharma@campus.edu"]
        rohan_id = user_ids["rohan.verma@campus.edu"]
        ananya_id = user_ids["ananya.iyer@campus.edu"]

        # 2. Seed College Events relative to current Asia/Kolkata date (Upcoming, Ongoing & Completed)
        events_data = [
            (
                "CodeSprint 24-Hour Hackathon",
                "Build innovative AI, FinTech, and Smart Campus solutions in teams of up to 4. Includes mentorship from industry engineers and a ₹1,00,000 prize pool.",
                _d(3),
                "09:00 AM",
                _d(3),
                _d(4),
                "09:00",
                "09:00",
                "Innovation Hub & Turing Block",
                "Technical",
                120,
                "/static/images/event-technical.png",
                "approved",
                priya_id,
            ),
            (
                "AI & Autonomous Robotics Expo",
                "Live showcase of student-built rovers, computer vision drones, and generative AI prototypes alongside keynote talks from robotics researchers.",
                _d(0),
                "12:00 AM",
                _d(0),
                _d(1),
                "00:00",
                "23:59",
                "Main Engineering Atrium",
                "Technical",
                80,
                "/static/images/event-robotics.png",
                "approved",
                priya_id,
            ),
            (
                "CyberShield Capture The Flag",
                "Jeopardy-style cybersecurity competition testing web exploitation, cryptography, reverse engineering, and digital forensics skills.",
                _d(10),
                "02:00 PM",
                _d(10),
                _d(10),
                "14:00",
                "18:00",
                "Cyber Lab 302",
                "Technical",
                60,
                "/static/images/event-technical.png",
                "pending",
                priya_id,
            ),
            (
                "Rhythm & Resonance: Battle of Bands",
                "Campus rock, indie, and fusion bands compete under concert lighting on the Open Air Amphitheatre stage. Open to solo vocalists and full ensembles.",
                _d(5),
                "06:00 PM",
                _d(5),
                _d(5),
                "18:00",
                "22:00",
                "Open Air Amphitheatre",
                "Cultural",
                200,
                "/static/images/event-cultural.png",
                "approved",
                rohan_id,
            ),
            (
                "Aurora Night – Fashion & Dance Gala",
                "The flagship cultural evening celebrating choreography, contemporary couture, and vibrant stage storytelling.",
                _d(-4),
                "07:00 PM",
                _d(-4),
                _d(-4),
                "19:00",
                "22:30",
                "Centenary Auditorium",
                "Cultural",
                150,
                "/static/images/event-gala.png",
                "approved",
                rohan_id,
            ),
            (
                "Spotlight Street Theatre Showcase",
                "Nukkad Natak and experimental theatre groups perform thought-provoking social dramas across the Central Courtyard.",
                _d(14),
                "04:30 PM",
                _d(14),
                _d(14),
                "16:30",
                "19:30",
                "Central Courtyard Plaza",
                "Cultural",
                90,
                "/static/images/event-cultural.png",
                "pending",
                rohan_id,
            ),
            (
                "Campus Premier T10 Cricket Cup",
                "Inter-departmental knockout cricket tournament with live digital scoreboard, commentary, and championship trophy.",
                _d(7),
                "08:00 AM",
                _d(7),
                _d(8),
                "08:00",
                "18:00",
                "University Oval Stadium",
                "Sports",
                64,
                "/static/images/event-sports.png",
                "approved",
                ananya_id,
            ),
            (
                "Blaze Track & Athletics Championship",
                "100m sprint, 4x100m relay, long jump, and basketball 3v3 showdown uniting campus athletes for ultimate glory.",
                _d(-2),
                "07:30 AM",
                _d(-2),
                _d(-2),
                "07:30",
                "17:00",
                "Olympic Synthetic Track",
                "Sports",
                100,
                "/static/images/event-athletics.png",
                "approved",
                ananya_id,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO events (title, description, date, time, start_date, end_date, start_time, end_time, venue, category, capacity, image_path, status, manager_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(*row, now_str) for row in events_data],
        )

        event_ids = {
            row["title"]: row["id"]
            for row in conn.execute("SELECT id, title FROM events").fetchall()
        }

        aarav_id = user_ids["aarav@student.edu"]
        diya_id = user_ids["diya@student.edu"]
        kabir_id = user_ids["kabir@student.edu"]
        meera_id = user_ids["meera@student.edu"]
        sid_id = user_ids["siddharth@student.edu"]
        sanya_id = user_ids["sanya@student.edu"]

        # 3. Seed Registrations (approved events only)
        sample_registrations = [
            (aarav_id, event_ids["CodeSprint 24-Hour Hackathon"], "Team Lead - NeuralCampus", True, priya_id),
            (diya_id, event_ids["CodeSprint 24-Hour Hackathon"], "Embedded IoT Developer", True, priya_id),
            (sid_id, event_ids["CodeSprint 24-Hour Hackathon"], "Backend & Cloud", False, None),
            (sanya_id, event_ids["CodeSprint 24-Hour Hackathon"], "UI/UX Designer", False, None),
            (aarav_id, event_ids["AI & Autonomous Robotics Expo"], "Visitor + Demo Attendee", True, priya_id),
            (diya_id, event_ids["AI & Autonomous Robotics Expo"], "Drone Rover Team", False, None),
            (meera_id, event_ids["Rhythm & Resonance: Battle of Bands"], "Acoustic Ensemble", True, rohan_id),
            (kabir_id, event_ids["Rhythm & Resonance: Battle of Bands"], "Audience Pass", False, None),
            (sanya_id, event_ids["Rhythm & Resonance: Battle of Bands"], "Audience Pass", True, rohan_id),
            (meera_id, event_ids["Aurora Night – Fashion & Dance Gala"], "Choreography Squad", False, None),
            (diya_id, event_ids["Aurora Night – Fashion & Dance Gala"], "VIP Student Pass", True, rohan_id),
            (kabir_id, event_ids["Campus Premier T10 Cricket Cup"], "All-rounder - BBA XI", True, ananya_id),
            (sid_id, event_ids["Campus Premier T10 Cricket Cup"], "Fast Bowler - ME XI", False, None),
            (aarav_id, event_ids["Blaze Track & Athletics Championship"], "100m Sprint", False, None),
            (sanya_id, event_ids["Blaze Track & Athletics Championship"], "4x100m Relay", True, ananya_id),
        ]

        for student_id, event_id, notes, checked_in, verifier_id in sample_registrations:
            ticket_id = _generate_seed_ticket_id(event_id, student_id)
            cur = conn.execute(
                """
                INSERT INTO registrations (student_id, event_id, ticket_id, registration_date, notes)
                VALUES (?, ?, ?, ?, ?)
                """,
                (student_id, event_id, ticket_id, now_str, notes),
            )
            reg_id = cur.lastrowid
            if qr_generator:
                qr_generator(ticket_id)

            if checked_in:
                conn.execute(
                    """
                    INSERT INTO attendance (registration_id, attendance_status, check_in_time, verified_by)
                    VALUES (?, 'present', ?, ?)
                    """,
                    (reg_id, now_str, verifier_id),
                )

        conn.commit()
    finally:
        conn.close()
