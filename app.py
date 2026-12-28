"""Campus Event Management System (Flask Backend)."""

from __future__ import annotations

import calendar as py_calendar
import json
import os
import secrets
from datetime import date as dt_date, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from database import get_connection, get_db_path, init_db, normalize_time_to_24h, seed_sample_data
from utils import (
    build_analytics_data,
    compute_event_lifecycle_status,
    decode_qr_from_image_bytes,
    enrich_event,
    format_event_duration,
    format_time_12h,
    generate_csv_export,
    generate_qr_code,
    generate_report_charts,
    generate_ticket_card_png,
    generate_ticket_id,
    get_ist_now,
    is_valid_email,
    parse_event_datetime,
    save_uploaded_image,
)

BASE_DIR = Path(__file__).resolve().parent
VALID_CATEGORIES = ("Technical", "Cultural", "Sports")
PRESET_EVENT_IMAGES = {
    "Technical": "/static/images/event-technical.png",
    "Robotics": "/static/images/event-robotics.png",
    "Cultural": "/static/images/event-cultural.png",
    "Gala": "/static/images/event-gala.png",
    "Sports": "/static/images/event-sports.png",
    "Athletics": "/static/images/event-athletics.png",
}


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    """Create and configure the Campus Event Management Flask application."""
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config.update(
        SECRET_KEY=os.environ.get("CAMPUS_SECRET_KEY", "campus-events-dev-secret-key-2026"),
        DATABASE=str(get_db_path()),
        QR_DIR=BASE_DIR / "static" / "qrcodes",
        UPLOAD_DIR=BASE_DIR / "static" / "uploads",
        CHARTS_DIR=BASE_DIR / "static" / "charts",
        MAX_CONTENT_LENGTH=5 * 1024 * 1024,  # 5 MB image upload limit
        CSRF_ENABLED=True,
    )
    if test_config:
        app.config.update(test_config)

    # Ensure runtime directories and SQLite database exist
    for folder_key in ("QR_DIR", "UPLOAD_DIR", "CHARTS_DIR"):
        Path(app.config[folder_key]).mkdir(parents=True, exist_ok=True)

    db_path = Path(app.config["DATABASE"])
    init_db(db_path)
    seed_sample_data(
        db_path,
        qr_generator=lambda tid: generate_qr_code(tid, Path(app.config["QR_DIR"])),
    )

    # ------------------------------------------------------------------
    # Request Lifecycle & Security Helpers
    # ------------------------------------------------------------------
    def get_db():
        if "db" not in g:
            g.db = get_connection(app.config["DATABASE"])
        return g.db

    @app.teardown_appcontext
    def close_db(exc: BaseException | None = None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def get_csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        return {
            "csrf_token": get_csrf_token,
            "current_user": {
                "id": session.get("user_id"),
                "name": session.get("user_name"),
                "email": session.get("user_email"),
                "role": session.get("user_role"),
            }
            if session.get("user_id")
            else None,
            "valid_categories": VALID_CATEGORIES,
            "preset_images": PRESET_EVENT_IMAGES,
        }

    @app.before_request
    def verify_csrf() -> None:
        if not app.config.get("CSRF_ENABLED", True):
            return
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            expected = session.get("csrf_token")
            submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not expected or not submitted or not secrets.compare_digest(expected, submitted):
                abort(400, description="Invalid or missing CSRF token. Please refresh and try again.")

    def login_required(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if not session.get("user_id"):
                flash("Please sign in to continue.", "warning")
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)

        return wrapped

    def roles_required(*roles: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(view: Callable[..., Any]) -> Callable[..., Any]:
            @wraps(view)
            def wrapped(*args: Any, **kwargs: Any) -> Any:
                if not session.get("user_id"):
                    flash("Please sign in to access this page.", "warning")
                    return redirect(url_for("login", next=request.path))
                if session.get("user_role") not in roles:
                    flash("You do not have permission to access that resource.", "danger")
                    return redirect(url_for("dashboard_redirect"))
                return view(*args, **kwargs)

            return wrapped

        return decorator

    def _dashboard_url_for_role(role: str | None) -> str:
        if role == "admin":
            return url_for("admin_dashboard")
        if role == "manager":
            return url_for("manager_dashboard")
        if role == "student":
            return url_for("student_dashboard")
        return url_for("index")

    def _extract_ticket_code(raw_ticket_code: str) -> str:
        ticket_id = raw_ticket_code.strip()
        if ticket_id.startswith("{"):
            try:
                parsed = json.loads(ticket_id)
                ticket_id = str(parsed.get("ticket_id", "")).strip()
            except json.JSONDecodeError:
                pass
        return ticket_id

    def _lookup_ticket_details(
        raw_ticket_code: str,
        viewer_id: int,
        viewer_role: str,
    ) -> dict[str, Any]:
        """Inspect a ticket ID / QR payload and return full student & event details without marking attendance."""
        ticket_id = _extract_ticket_code(raw_ticket_code)
        if not ticket_id:
            return {
                "status": "invalid",
                "title": "Invalid Ticket",
                "message": "Please provide or scan a valid Ticket ID.",
            }

        db = get_db()
        reg = db.execute(
            """
            SELECT
                r.id AS registration_id,
                r.ticket_id,
                r.registration_date,
                r.notes,
                s.id AS student_id,
                s.name AS student_name,
                s.email AS student_email,
                s.phone AS student_phone,
                s.department AS student_department,
                e.id AS event_id,
                e.title AS event_title,
                e.description AS event_description,
                e.date AS event_date,
                e.time AS event_time,
                e.start_date AS event_start_date,
                e.end_date AS event_end_date,
                e.start_time AS event_start_time,
                e.end_time AS event_end_time,
                e.venue AS event_venue,
                e.category AS event_category,
                e.capacity AS event_capacity,
                e.status AS event_status,
                e.manager_id,
                m.name AS event_manager_name,
                (SELECT COUNT(*) FROM registrations r2 WHERE r2.event_id = e.id) AS event_registered_count,
                (SELECT COUNT(*) FROM attendance a2 JOIN registrations r3 ON r3.id = a2.registration_id WHERE r3.event_id = e.id AND a2.attendance_status = 'present') AS event_present_count,
                COALESCE(a.attendance_status, 'registered') AS attendance_status,
                a.check_in_time
            FROM registrations r
            JOIN users s ON s.id = r.student_id
            JOIN events e ON e.id = r.event_id
            JOIN users m ON m.id = e.manager_id
            LEFT JOIN attendance a ON a.registration_id = r.id
            WHERE UPPER(r.ticket_id) = UPPER(?)
            """,
            (ticket_id,),
        ).fetchone()

        if not reg:
            return {
                "status": "invalid",
                "title": "Invalid Ticket ID",
                "message": f"No registration was found matching ticket '{ticket_id}'.",
            }

        ticket_dict = dict(reg)
        ev_proxy = {
            "start_date": ticket_dict.get("event_start_date") or ticket_dict.get("event_date"),
            "end_date": ticket_dict.get("event_end_date") or ticket_dict.get("event_start_date") or ticket_dict.get("event_date"),
            "start_time": ticket_dict.get("event_start_time") or ticket_dict.get("event_time"),
            "end_time": ticket_dict.get("event_end_time") or ticket_dict.get("event_start_time") or ticket_dict.get("event_time"),
        }
        ticket_dict["event_duration_label"] = format_event_duration(ev_proxy)
        ticket_dict["event_lifecycle_status"] = compute_event_lifecycle_status(ev_proxy)

        if viewer_role == "manager" and reg["manager_id"] != viewer_id:
            return {
                "status": "unauthorized",
                "title": "Unauthorized Event",
                "message": f"Ticket belongs to '{reg['event_title']}', which is managed by another Event Manager.",
                "ticket": ticket_dict,
            }

        if reg["event_status"] != "approved":
            return {
                "status": "invalid",
                "title": "Event Not Active",
                "message": f"The event '{reg['event_title']}' is not currently approved.",
                "ticket": ticket_dict,
            }

        checked_in = reg["attendance_status"] == "present"
        return {
            "status": "lookup",
            "title": f"Student Details – {reg['student_name']}",
            "message": (
                f"Already checked in at {reg['check_in_time']}."
                if checked_in
                else "Valid registered ticket. Ready for check-in."
            ),
            "ticket": ticket_dict,
            "check_in_time": reg["check_in_time"],
        }

    def _verify_ticket_logic(
        raw_ticket_code: str,
        verifier_id: int,
        verifier_role: str,
    ) -> dict[str, Any]:
        """Validate a ticket code and mark attendance if eligible and unused."""
        lookup = _lookup_ticket_details(raw_ticket_code, verifier_id, verifier_role)
        if lookup["status"] in ("invalid", "unauthorized"):
            return lookup

        reg = lookup["ticket"]
        db = get_db()
        existing = db.execute(
            "SELECT * FROM attendance WHERE registration_id = ?",
            (reg["registration_id"],),
        ).fetchone()

        if existing and existing["attendance_status"] == "present":
            return {
                "status": "duplicate",
                "title": "Already Checked In",
                "message": f"{reg['student_name']} already checked in at {existing['check_in_time']}.",
                "ticket": reg,
                "check_in_time": existing["check_in_time"],
            }

        now_str = get_ist_now().strftime("%Y-%m-%d %H:%M:%S")
        if existing:
            db.execute(
                """
                UPDATE attendance
                SET attendance_status = 'present', check_in_time = ?, verified_by = ?
                WHERE id = ?
                """,
                (now_str, verifier_id, existing["id"]),
            )
        else:
            db.execute(
                """
                INSERT INTO attendance (registration_id, attendance_status, check_in_time, verified_by)
                VALUES (?, 'present', ?, ?)
                """,
                (reg["registration_id"], now_str, verifier_id),
            )
        db.commit()

        reg["attendance_status"] = "present"
        reg["check_in_time"] = now_str
        return {
            "status": "valid",
            "title": "Valid Ticket – Check-In Confirmed!",
            "message": f"{reg['student_name']} has been checked in for '{reg['event_title']}'.",
            "ticket": reg,
            "check_in_time": now_str,
        }

    # ------------------------------------------------------------------
    # 1. Public Website Pages
    # ------------------------------------------------------------------
    @app.route("/")
    def index():
        db = get_db()
        selected_category = request.args.get("category", "All").strip()
        if selected_category not in (*VALID_CATEGORIES, "All"):
            selected_category = "All"

        stats = {
            "total_events": db.execute("SELECT COUNT(*) FROM events WHERE status = 'approved'").fetchone()[0],
            "registered_students": db.execute("SELECT COUNT(*) FROM users WHERE role = 'student'").fetchone()[0],
            "event_managers": db.execute("SELECT COUNT(*) FROM users WHERE role = 'manager'").fetchone()[0],
            "total_registrations": db.execute("SELECT COUNT(*) FROM registrations").fetchone()[0],
        }

        query = """
            SELECT
                e.*,
                u.name AS manager_name,
                COUNT(r.id) AS registered_count
            FROM events e
            JOIN users u ON u.id = e.manager_id
            LEFT JOIN registrations r ON r.event_id = e.id
            WHERE e.status = 'approved'
        """
        params: list[Any] = []
        if selected_category != "All":
            query += " AND e.category = ?"
            params.append(selected_category)

        query += " GROUP BY e.id ORDER BY COALESCE(NULLIF(e.start_date, ''), e.date) ASC"
        now_ist = get_ist_now()
        enriched = [enrich_event(row, now=now_ist) for row in db.execute(query, params).fetchall()]
        # Show ongoing and upcoming events first, then completed
        priority = {"ongoing": 0, "upcoming": 1, "completed": 2}
        enriched.sort(key=lambda e: (priority.get(e["lifecycle_status"], 3), e["start_date"], e["start_time"]))
        upcoming_events = enriched[:6]

        return render_template(
            "index.html",
            stats=stats,
            upcoming_events=upcoming_events,
            selected_category=selected_category,
        )

    @app.route("/about")
    def about():
        db = get_db()
        stats = {
            "total_events": db.execute("SELECT COUNT(*) FROM events WHERE status = 'approved'").fetchone()[0],
            "registered_students": db.execute("SELECT COUNT(*) FROM users WHERE role = 'student'").fetchone()[0],
            "event_managers": db.execute("SELECT COUNT(*) FROM users WHERE role = 'manager'").fetchone()[0],
            "check_ins": db.execute("SELECT COUNT(*) FROM attendance WHERE attendance_status = 'present'").fetchone()[0],
        }
        return render_template("about.html", stats=stats)

    @app.route("/events")
    def events():
        db = get_db()
        search_q = request.args.get("q", "").strip()
        category = request.args.get("category", "All").strip()
        status_filter = request.args.get("status", "all").strip().lower()
        sort_by = request.args.get("sort", "date").strip()

        if category not in (*VALID_CATEGORIES, "All"):
            category = "All"
        if status_filter not in ("all", "upcoming", "ongoing", "completed"):
            status_filter = "all"

        sql = """
            SELECT
                e.*,
                u.name AS manager_name,
                COUNT(r.id) AS registered_count
            FROM events e
            JOIN users u ON u.id = e.manager_id
            LEFT JOIN registrations r ON r.event_id = e.id
            WHERE e.status = 'approved'
        """
        params: list[Any] = []
        if category != "All":
            sql += " AND e.category = ?"
            params.append(category)

        if search_q:
            sql += " AND (e.title LIKE ? OR e.description LIKE ? OR e.venue LIKE ?)"
            like = f"%{search_q}%"
            params.extend([like, like, like])

        sql += " GROUP BY e.id"
        if sort_by == "popular":
            sql += " ORDER BY registered_count DESC, COALESCE(NULLIF(e.start_date, ''), e.date) ASC"
        else:
            sql += " ORDER BY COALESCE(NULLIF(e.start_date, ''), e.date) ASC"

        now_ist = get_ist_now()
        events_list = [enrich_event(row, now=now_ist) for row in db.execute(sql, params).fetchall()]
        if status_filter != "all":
            events_list = [e for e in events_list if e["lifecycle_status"] == status_filter]

        return render_template(
            "events.html",
            events=events_list,
            search_q=search_q,
            selected_category=category,
            selected_status=status_filter,
            sort_by=sort_by,
        )

    @app.route("/calendar")
    def event_calendar():
        db = get_db()
        now_ist = get_ist_now()
        today = now_ist.date()

        view_mode = request.args.get("view", "month").strip().lower()
        if view_mode not in ("month", "week", "day"):
            view_mode = "month"

        selected_category = request.args.get("category", "All").strip()
        if selected_category not in (*VALID_CATEGORIES, "All"):
            selected_category = "All"

        # Resolve target date / month / year
        year = request.args.get("year", type=int) or today.year
        month = request.args.get("month", type=int) or today.month
        if month < 1:
            month = 12
            year -= 1
        elif month > 12:
            month = 1
            year += 1

        raw_date = request.args.get("date", "").strip()
        focus_date = today
        if raw_date:
            try:
                focus_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
                year = focus_date.year
                month = focus_date.month
            except ValueError:
                focus_date = today
        elif request.args.get("year") or request.args.get("month"):
            focus_date = dt_date(year, month, 1)

        sql = """
            SELECT
                e.*,
                u.name AS manager_name,
                COUNT(r.id) AS registered_count
            FROM events e
            JOIN users u ON u.id = e.manager_id
            LEFT JOIN registrations r ON r.event_id = e.id
            WHERE e.status = 'approved'
        """
        params: list[Any] = []
        if selected_category != "All":
            sql += " AND e.category = ?"
            params.append(selected_category)
        sql += " GROUP BY e.id ORDER BY COALESCE(NULLIF(e.start_date, ''), e.date) ASC"

        all_events = [enrich_event(row, now=now_ist) for row in db.execute(sql, params).fetchall()]

        # Map each event onto every day between start_date and end_date
        events_by_day: dict[str, list[dict[str, Any]]] = {}
        for ev in all_events:
            try:
                s_dt = datetime.strptime(ev["start_date"], "%Y-%m-%d").date()
                e_dt = datetime.strptime(ev["end_date"], "%Y-%m-%d").date()
            except ValueError:
                continue
            if e_dt < s_dt:
                e_dt = s_dt
            cur = s_dt
            while cur <= e_dt:
                key = cur.strftime("%Y-%m-%d")
                events_by_day.setdefault(key, []).append(ev)
                cur += timedelta(days=1)

        # Build navigation & view grids
        cal = py_calendar.Calendar(firstweekday=6)  # Sunday first
        month_weeks: list[list[dict[str, Any]]] = []
        if view_mode == "month":
            for week in cal.monthdatescalendar(year, month):
                week_cells = []
                for d in week:
                    key = d.strftime("%Y-%m-%d")
                    week_cells.append(
                        {
                            "date": d,
                            "iso": key,
                            "in_month": (d.month == month),
                            "is_today": (d == today),
                            "events": events_by_day.get(key, []),
                        }
                    )
                month_weeks.append(week_cells)

        week_days: list[dict[str, Any]] = []
        if view_mode == "week":
            # Sunday-start week containing focus_date
            days_since_sunday = (focus_date.weekday() + 1) % 7
            week_start = focus_date - timedelta(days=days_since_sunday)
            for i in range(7):
                d = week_start + timedelta(days=i)
                key = d.strftime("%Y-%m-%d")
                week_days.append(
                    {
                        "date": d,
                        "iso": key,
                        "day_name": d.strftime("%A"),
                        "label": d.strftime("%d %b %Y"),
                        "is_today": (d == today),
                        "events": events_by_day.get(key, []),
                    }
                )

        day_events = events_by_day.get(focus_date.strftime("%Y-%m-%d"), [])

        # Previous / Next parameters
        prev_month = month - 1 if month > 1 else 12
        prev_year = year if month > 1 else year - 1
        next_month = month + 1 if month < 12 else 1
        next_year = year if month < 12 else year + 1

        prev_week_date = (focus_date - timedelta(days=7)).strftime("%Y-%m-%d")
        next_week_date = (focus_date + timedelta(days=7)).strftime("%Y-%m-%d")
        prev_day_date = (focus_date - timedelta(days=1)).strftime("%Y-%m-%d")
        next_day_date = (focus_date + timedelta(days=1)).strftime("%Y-%m-%d")

        if view_mode == "month":
            period_label = dt_date(year, month, 1).strftime("%B %Y")
        elif view_mode == "week":
            period_label = f"{week_days[0]['date'].strftime('%d %b')} – {week_days[-1]['date'].strftime('%d %b %Y')}"
        else:
            period_label = focus_date.strftime("%A, %d %B %Y")

        return render_template(
            "calendar.html",
            view_mode=view_mode,
            year=year,
            month=month,
            focus_date=focus_date.strftime("%Y-%m-%d"),
            today_iso=today.strftime("%Y-%m-%d"),
            period_label=period_label,
            month_weeks=month_weeks,
            week_days=week_days,
            day_events=day_events,
            all_events=all_events,
            selected_category=selected_category,
            prev_year=prev_year,
            prev_month=prev_month,
            next_year=next_year,
            next_month=next_month,
            prev_week_date=prev_week_date,
            next_week_date=next_week_date,
            prev_day_date=prev_day_date,
            next_day_date=next_day_date,
        )

    @app.route("/events/<int:event_id>")
    def event_details(event_id: int):
        db = get_db()
        event_row = db.execute(
            """
            SELECT
                e.*,
                u.name AS manager_name,
                u.department AS manager_department,
                u.email AS manager_email,
                COUNT(r.id) AS registered_count
            FROM events e
            JOIN users u ON u.id = e.manager_id
            LEFT JOIN registrations r ON r.event_id = e.id
            WHERE e.id = ?
            GROUP BY e.id
            """,
            (event_id,),
        ).fetchone()

        if not event_row:
            abort(404)

        event = enrich_event(event_row)
        user_role = session.get("user_role")
        user_id = session.get("user_id")
        if event["status"] != "approved":
            is_owner = user_role == "manager" and event["manager_id"] == user_id
            if user_role != "admin" and not is_owner:
                flash("This event is currently pending approval or unavailable.", "warning")
                return redirect(url_for("events"))

        existing_registration = None
        if user_id and user_role == "student":
            existing_registration = db.execute(
                "SELECT * FROM registrations WHERE student_id = ? AND event_id = ?",
                (user_id, event_id),
            ).fetchone()

        seats_left = max(0, event["capacity"] - event["registered_count"])
        return render_template(
            "event_details.html",
            event=event,
            existing_registration=existing_registration,
            seats_left=seats_left,
        )

    @app.route("/contact", methods=["GET", "POST"])
    def contact():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip()
            subject = request.form.get("subject", "").strip()
            message = request.form.get("message", "").strip()

            if not name or not subject or not message or not is_valid_email(email):
                flash("Please fill in your name, a valid email address, subject, and message.", "danger")
                return render_template("contact.html", form_data=request.form)

            db = get_db()
            db.execute(
                """
                INSERT INTO contact_messages (name, email, subject, message, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, email, subject, message, get_ist_now().strftime("%Y-%m-%d %H:%M:%S")),
            )
            db.commit()
            flash("Thank you for reaching out! Your message has been sent to the Campus Events Organizing Committee.", "success")
            return redirect(url_for("contact"))

        return render_template("contact.html", form_data={})

    # ------------------------------------------------------------------
    # 2. Authentication (Admin, Event Manager, Student) & Student Signup
    # ------------------------------------------------------------------
    def _handle_role_login(default_role: str | None = None):
        if session.get("user_id"):
            return redirect(url_for("dashboard_redirect"))

        selected_role = request.args.get("role", default_role or "student").strip().lower()
        if selected_role not in ("admin", "manager", "student"):
            selected_role = "student"

        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            posted_role = request.form.get("login_role", "").strip().lower()
            if posted_role in ("admin", "manager", "student"):
                selected_role = posted_role
            next_url = request.args.get("next", "")

            if not email or not password:
                flash("Email and password are required.", "danger")
                return render_template("login.html", email=email, selected_role=selected_role, portal_locked=bool(default_role))

            db = get_db()
            user = db.execute("SELECT * FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
            if not user or not check_password_hash(user["password_hash"], password):
                flash("Invalid email or password. Please try again.", "danger")
                return render_template("login.html", email=email, selected_role=selected_role, portal_locked=bool(default_role))

            # Only enforce strict portal role when signing in on a dedicated /login/<role> URL
            if default_role in ("admin", "manager", "student") and user["role"] != default_role:
                role_names = {"admin": "Admin", "manager": "Event Manager", "student": "Student"}
                flash(
                    f"This account belongs to the {role_names[user['role']]} portal. Please use the {role_names[user['role']]} Login tab.",
                    "warning",
                )
                return render_template("login.html", email=email, selected_role=user["role"], portal_locked=False)

            session.clear()
            session["user_id"] = user["id"]
            session["user_name"] = user["name"]
            session["user_email"] = user["email"]
            session["user_role"] = user["role"]
            session["csrf_token"] = secrets.token_urlsafe(32)

            flash(f"Welcome back, {user['name']}!", "success")
            if next_url and next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(_dashboard_url_for_role(user["role"]))

        return render_template("login.html", email="", selected_role=selected_role, portal_locked=bool(default_role))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        return _handle_role_login(None)

    @app.route("/login/admin", methods=["GET", "POST"])
    def login_admin():
        return _handle_role_login("admin")

    @app.route("/login/manager", methods=["GET", "POST"])
    def login_manager():
        return _handle_role_login("manager")

    @app.route("/login/student", methods=["GET", "POST"])
    def login_student():
        return _handle_role_login("student")

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        if session.get("user_id"):
            return redirect(url_for("dashboard_redirect"))

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            department = request.form.get("department", "").strip()
            phone = request.form.get("phone", "").strip()
            password = request.form.get("password", "")
            confirm_password = request.form.get("confirm_password", "")

            errors: list[str] = []
            if len(name) < 2:
                errors.append("Full name must be at least 2 characters.")
            if not is_valid_email(email):
                errors.append("Please enter a valid email address.")
            if len(password) < 6:
                errors.append("Password must be at least 6 characters.")
            if password != confirm_password:
                errors.append("Passwords do not match.")

            db = get_db()
            if not errors:
                existing = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
                if existing:
                    errors.append("An account with this email is already registered.")

            if errors:
                for err in errors:
                    flash(err, "danger")
                return render_template("signup.html", form_data=request.form)

            now_str = get_ist_now().strftime("%Y-%m-%d %H:%M:%S")
            cur = db.execute(
                """
                INSERT INTO users (name, email, password_hash, role, department, phone, created_at)
                VALUES (?, ?, ?, 'student', ?, ?, ?)
                """,
                (name, email, generate_password_hash(password), department, phone, now_str),
            )
            db.commit()

            session.clear()
            session["user_id"] = cur.lastrowid
            session["user_name"] = name
            session["user_email"] = email
            session["user_role"] = "student"
            session["csrf_token"] = secrets.token_urlsafe(32)

            flash("Account created successfully! Welcome to Campus Events.", "success")
            return redirect(url_for("student_dashboard"))

        return render_template("signup.html", form_data={})

    @app.route("/logout", methods=["GET", "POST"])
    def logout():
        session.clear()
        flash("You have been logged out securely.", "info")
        return redirect(url_for("index"))

    @app.route("/dashboard")
    @login_required
    def dashboard_redirect():
        return redirect(_dashboard_url_for_role(session.get("user_role")))

    # ------------------------------------------------------------------
    # 3. Admin Dashboard & Management Routes
    # ------------------------------------------------------------------
    @app.route("/admin/dashboard")
    @roles_required("admin")
    def admin_dashboard():
        db = get_db()
        role_filter = request.args.get("role", "all").strip()
        if role_filter not in ("all", "admin", "manager", "student"):
            role_filter = "all"

        active_tab = request.args.get("tab", "").strip().lower()
        if not active_tab:
            active_tab = "users" if "role" in request.args else "events"
        if active_tab not in ("events", "managers", "users", "registrations"):
            active_tab = "events"

        now_ist = get_ist_now()
        raw_events = db.execute(
            """
            SELECT
                e.*,
                u.name AS manager_name,
                COUNT(r.id) AS registered_count
            FROM events e
            JOIN users u ON u.id = e.manager_id
            LEFT JOIN registrations r ON r.event_id = e.id
            GROUP BY e.id
            ORDER BY CASE e.status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, COALESCE(NULLIF(e.start_date, ''), e.date) ASC
            """
        ).fetchall()
        events_list = [enrich_event(row, now=now_ist) for row in raw_events]

        stats = {
            "total_users": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "total_managers": db.execute("SELECT COUNT(*) FROM users WHERE role = 'manager'").fetchone()[0],
            "total_students": db.execute("SELECT COUNT(*) FROM users WHERE role = 'student'").fetchone()[0],
            "total_events": len(events_list),
            "pending_events": sum(1 for e in events_list if e["status"] == "pending"),
            "upcoming_events": sum(1 for e in events_list if e["status"] == "approved" and e["lifecycle_status"] == "upcoming"),
            "ongoing_events": sum(1 for e in events_list if e["status"] == "approved" and e["lifecycle_status"] == "ongoing"),
            "completed_events": sum(1 for e in events_list if e["status"] == "approved" and e["lifecycle_status"] == "completed"),
            "total_registrations": db.execute("SELECT COUNT(*) FROM registrations").fetchone()[0],
            "present_count": db.execute("SELECT COUNT(*) FROM attendance WHERE attendance_status = 'present'").fetchone()[0],
        }

        managers = db.execute(
            """
            SELECT u.*, COUNT(e.id) AS event_count
            FROM users u
            LEFT JOIN events e ON e.manager_id = u.id
            WHERE u.role = 'manager'
            GROUP BY u.id
            ORDER BY u.created_at DESC
            """
        ).fetchall()

        assignable_managers = db.execute(
            "SELECT id, name, role FROM users WHERE role IN ('manager', 'admin') ORDER BY role DESC, name ASC"
        ).fetchall()

        users_query = "SELECT * FROM users"
        user_params: list[Any] = []
        if role_filter != "all":
            users_query += " WHERE role = ?"
            user_params.append(role_filter)
        users_query += " ORDER BY role ASC, created_at DESC"
        users = db.execute(users_query, user_params).fetchall()

        recent_registrations = db.execute(
            """
            SELECT
                r.ticket_id,
                r.registration_date,
                s.name AS student_name,
                s.email AS student_email,
                e.title AS event_title,
                e.category,
                COALESCE(a.attendance_status, 'pending') AS attendance_status,
                a.check_in_time
            FROM registrations r
            JOIN users s ON s.id = r.student_id
            JOIN events e ON e.id = r.event_id
            LEFT JOIN attendance a ON a.registration_id = r.id
            ORDER BY r.registration_date DESC
            LIMIT 25
            """
        ).fetchall()

        contact_messages = db.execute(
            "SELECT * FROM contact_messages ORDER BY created_at DESC LIMIT 10"
        ).fetchall()

        return render_template(
            "admin_dashboard.html",
            stats=stats,
            events=events_list,
            managers=managers,
            assignable_managers=assignable_managers,
            users=users,
            role_filter=role_filter,
            active_tab=active_tab,
            recent_registrations=recent_registrations,
            contact_messages=contact_messages,
        )

    @app.route("/admin/managers/add", methods=["POST"])
    @roles_required("admin")
    def admin_add_manager():
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        department = request.form.get("department", "").strip()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")

        if len(name) < 2 or not is_valid_email(email) or len(password) < 6:
            flash("Valid name, email, and a password of at least 6 characters are required.", "danger")
            return redirect(url_for("admin_dashboard"))

        db = get_db()
        if db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email,)).fetchone():
            flash("A user with this email already exists.", "danger")
            return redirect(url_for("admin_dashboard"))

        db.execute(
            """
            INSERT INTO users (name, email, password_hash, role, department, phone, created_at)
            VALUES (?, ?, ?, 'manager', ?, ?, ?)
            """,
            (name, email, generate_password_hash(password), department, phone, get_ist_now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        db.commit()
        flash(f"Event Manager '{name}' added successfully.", "success")
        return redirect(url_for("admin_dashboard", tab="managers"))

    @app.route("/admin/managers/<int:user_id>/edit", methods=["POST"])
    @roles_required("admin")
    def admin_edit_manager(user_id: int):
        db = get_db()
        manager = db.execute("SELECT * FROM users WHERE id = ? AND role = 'manager'", (user_id,)).fetchone()
        if not manager:
            flash("Event Manager not found.", "danger")
            return redirect(url_for("admin_dashboard"))

        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        department = request.form.get("department", "").strip()
        phone = request.form.get("phone", "").strip()
        new_password = request.form.get("password", "").strip()

        if len(name) < 2 or not is_valid_email(email):
            flash("Valid name and email are required.", "danger")
            return redirect(url_for("admin_dashboard"))

        duplicate = db.execute(
            "SELECT id FROM users WHERE LOWER(email) = ? AND id != ?", (email, user_id)
        ).fetchone()
        if duplicate:
            flash("Another user already uses that email.", "danger")
            return redirect(url_for("admin_dashboard"))

        if new_password:
            if len(new_password) < 6:
                flash("New password must be at least 6 characters.", "danger")
                return redirect(url_for("admin_dashboard"))
            db.execute(
                """
                UPDATE users
                SET name = ?, email = ?, department = ?, phone = ?, password_hash = ?
                WHERE id = ?
                """,
                (name, email, department, phone, generate_password_hash(new_password), user_id),
            )
        else:
            db.execute(
                """
                UPDATE users
                SET name = ?, email = ?, department = ?, phone = ?
                WHERE id = ?
                """,
                (name, email, department, phone, user_id),
            )
        db.commit()
        flash(f"Updated Event Manager '{name}'.", "success")
        return redirect(url_for("admin_dashboard", tab="managers"))

    @app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
    @roles_required("admin")
    def admin_delete_user(user_id: int):
        if user_id == session.get("user_id"):
            flash("You cannot delete your own active admin account.", "warning")
            return redirect(url_for("admin_dashboard"))

        db = get_db()
        user = db.execute("SELECT id, name FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            flash("User not found.", "danger")
            return redirect(url_for("admin_dashboard"))

        db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        db.commit()
        flash(f"User '{user['name']}' deleted.", "info")
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/events/<int:event_id>/approve", methods=["POST"])
    @roles_required("admin")
    def admin_approve_event(event_id: int):
        db = get_db()
        event = db.execute("SELECT title FROM events WHERE id = ?", (event_id,)).fetchone()
        if not event:
            abort(404)
        db.execute("UPDATE events SET status = 'approved' WHERE id = ?", (event_id,))
        db.commit()
        flash(f"Event '{event['title']}' has been approved and is now live!", "success")
        return redirect(request.referrer or url_for("admin_dashboard"))

    @app.route("/admin/events/<int:event_id>/reject", methods=["POST"])
    @roles_required("admin")
    def admin_reject_event(event_id: int):
        db = get_db()
        event = db.execute("SELECT title FROM events WHERE id = ?", (event_id,)).fetchone()
        if not event:
            abort(404)
        db.execute("UPDATE events SET status = 'rejected' WHERE id = ?", (event_id,))
        db.commit()
        flash(f"Event '{event['title']}' has been rejected.", "warning")
        return redirect(request.referrer or url_for("admin_dashboard"))

    @app.route("/admin/events/<int:event_id>/assign-manager", methods=["POST"])
    @roles_required("admin")
    def admin_assign_event_manager(event_id: int):
        db = get_db()
        event = db.execute("SELECT id, title FROM events WHERE id = ?", (event_id,)).fetchone()
        if not event:
            abort(404)

        manager_id = request.form.get("manager_id", type=int)
        manager = db.execute(
            "SELECT id, name FROM users WHERE id = ? AND role IN ('manager', 'admin')",
            (manager_id,),
        ).fetchone()
        if not manager:
            flash("Please select a valid Event Manager.", "danger")
            return redirect(url_for("admin_dashboard"))

        db.execute("UPDATE events SET manager_id = ? WHERE id = ?", (manager["id"], event_id))
        db.commit()
        flash(f"Assigned '{manager['name']}' to manage '{event['title']}'.", "success")
        return redirect(request.referrer or url_for("admin_dashboard"))

    # ------------------------------------------------------------------
    # 4. Event Manager & Student Dashboards
    # ------------------------------------------------------------------
    @app.route("/manager/dashboard")
    @roles_required("manager")
    def manager_dashboard():
        db = get_db()
        manager_id = session["user_id"]
        selected_event_id = request.args.get("event_id", type=int)
        now_ist = get_ist_now()

        raw_events = db.execute(
            """
            SELECT
                e.*,
                COUNT(r.id) AS registered_count,
                SUM(CASE WHEN a.attendance_status = 'present' THEN 1 ELSE 0 END) AS present_count
            FROM events e
            LEFT JOIN registrations r ON r.event_id = e.id
            LEFT JOIN attendance a ON a.registration_id = r.id
            WHERE e.manager_id = ?
            GROUP BY e.id
            ORDER BY COALESCE(NULLIF(e.start_date, ''), e.date) ASC
            """,
            (manager_id,),
        ).fetchall()
        events_list = [enrich_event(row, now=now_ist) for row in raw_events]

        total_regs = sum(e["registered_count"] for e in events_list)
        total_present = sum((e["present_count"] or 0) for e in events_list)
        stats = {
            "total_events": len(events_list),
            "approved_events": sum(1 for e in events_list if e["status"] == "approved"),
            "pending_events": sum(1 for e in events_list if e["status"] == "pending"),
            "total_registrations": total_regs,
            "total_present": total_present,
        }

        reg_sql = """
            SELECT
                r.id AS registration_id,
                r.ticket_id,
                r.registration_date,
                r.notes,
                s.name AS student_name,
                s.email AS student_email,
                s.department AS student_department,
                e.id AS event_id,
                e.title AS event_title,
                COALESCE(a.attendance_status, 'absent') AS attendance_status,
                a.check_in_time
            FROM registrations r
            JOIN events e ON e.id = r.event_id
            JOIN users s ON s.id = r.student_id
            LEFT JOIN attendance a ON a.registration_id = r.id
            WHERE e.manager_id = ?
        """
        reg_params: list[Any] = [manager_id]
        if selected_event_id:
            reg_sql += " AND e.id = ?"
            reg_params.append(selected_event_id)
        reg_sql += " ORDER BY r.registration_date DESC"
        registrations = db.execute(reg_sql, reg_params).fetchall()

        return render_template(
            "manager_dashboard.html",
            stats=stats,
            events=events_list,
            registrations=registrations,
            selected_event_id=selected_event_id,
        )

    @app.route("/student/dashboard")
    @roles_required("student")
    def student_dashboard():
        db = get_db()
        student_id = session["user_id"]
        now_ist = get_ist_now()

        raw_regs = db.execute(
            """
            SELECT
                r.id AS registration_id,
                r.ticket_id,
                r.registration_date,
                r.notes,
                e.id AS event_id,
                e.title,
                e.date,
                e.time,
                e.start_date,
                e.end_date,
                e.start_time,
                e.end_time,
                e.venue,
                e.category,
                e.image_path,
                e.status AS event_status,
                COALESCE(a.attendance_status, 'registered') AS attendance_status,
                a.check_in_time
            FROM registrations r
            JOIN events e ON e.id = r.event_id
            LEFT JOIN attendance a ON a.registration_id = r.id
            WHERE r.student_id = ?
            ORDER BY COALESCE(NULLIF(e.start_date, ''), e.date) ASC
            """,
            (student_id,),
        ).fetchall()
        my_registrations = [enrich_event(row, now=now_ist) for row in raw_regs]

        registered_event_ids = {r["event_id"] for r in my_registrations}

        raw_available = db.execute(
            """
            SELECT
                e.*,
                u.name AS manager_name,
                COUNT(r.id) AS registered_count
            FROM events e
            JOIN users u ON u.id = e.manager_id
            LEFT JOIN registrations r ON r.event_id = e.id
            WHERE e.status = 'approved'
            GROUP BY e.id
            ORDER BY COALESCE(NULLIF(e.start_date, ''), e.date) ASC
            """
        ).fetchall()
        upcoming_available = [
            ev for ev in (enrich_event(r, now=now_ist) for r in raw_available)
            if ev["lifecycle_status"] != "completed"
        ][:6]

        stats = {
            "registered_count": len(my_registrations),
            "attended_count": sum(1 for r in my_registrations if r["attendance_status"] == "present"),
            "upcoming_count": sum(1 for r in my_registrations if r["lifecycle_status"] != "completed"),
        }

        return render_template(
            "student_dashboard.html",
            stats=stats,
            registrations=my_registrations,
            upcoming_available=upcoming_available,
            registered_event_ids=registered_event_ids,
        )

    # ------------------------------------------------------------------
    # 5. Create, Edit & Delete Events
    # ------------------------------------------------------------------
    def _parse_event_duration_inputs(form_data: Any) -> tuple[dict[str, str], list[str]]:
        """Extract and validate start/end date & time inputs with backward-compatible fallbacks."""
        errors: list[str] = []
        raw_start_date = (form_data.get("start_date") or form_data.get("date") or "").strip()
        raw_end_date = (form_data.get("end_date") or raw_start_date).strip()
        raw_start_time = (form_data.get("start_time") or form_data.get("time") or "").strip()
        raw_end_time = (form_data.get("end_time") or "").strip()

        if not raw_start_date or not raw_end_date or not raw_start_time:
            errors.append("Start date, end date, and start time are required.")

        start_time_24 = normalize_time_to_24h(raw_start_time) if raw_start_time else ""
        if raw_end_time:
            end_time_24 = normalize_time_to_24h(raw_end_time)
        elif start_time_24:
            # Fallback if legacy caller omits end_time
            try:
                end_dt_tmp = datetime.strptime(start_time_24, "%H:%M") + timedelta(hours=2)
                end_time_24 = "23:59" if end_dt_tmp.day > 1 else end_dt_tmp.strftime("%H:%M")
            except ValueError:
                end_time_24 = "17:00"
        else:
            end_time_24 = ""

        if not raw_end_time and not errors:
            errors.append("End time is required.")

        start_dt = parse_event_datetime(raw_start_date, start_time_24) if raw_start_date and start_time_24 else None
        end_dt = parse_event_datetime(raw_end_date, end_time_24) if raw_end_date and end_time_24 else None

        if raw_start_date and start_dt is None:
            errors.append("Start date or start time format is invalid.")
        if raw_end_date and end_dt is None:
            errors.append("End date or end time format is invalid.")
        if start_dt is not None and end_dt is not None and end_dt < start_dt:
            errors.append("End date and time cannot be earlier than start date and time.")

        parsed = {
            "start_date": raw_start_date,
            "end_date": raw_end_date,
            "start_time": start_time_24,
            "end_time": end_time_24,
            "date": raw_start_date,
            "time": format_time_12h(start_time_24) if start_time_24 else "",
        }
        return parsed, errors

    @app.route("/events/create", methods=["GET", "POST"])
    @roles_required("manager", "admin")
    def create_event():
        db = get_db()
        managers_list = (
            db.execute(
                "SELECT id, name, department, role FROM users WHERE role IN ('manager', 'admin') ORDER BY role DESC, name ASC"
            ).fetchall()
            if session["user_role"] == "admin"
            else []
        )

        if request.method == "POST":
            title = request.form.get("title", "").strip()
            description = request.form.get("description", "").strip()
            venue = request.form.get("venue", "").strip()
            category = request.form.get("category", "").strip()
            capacity_raw = request.form.get("capacity", "").strip()
            preset_image = request.form.get("preset_image", "").strip()
            selected_manager_id = request.form.get("manager_id", type=int)

            duration_data, duration_errors = _parse_event_duration_inputs(request.form)
            errors: list[str] = list(duration_errors)
            if len(title) < 3:
                errors.append("Event title must be at least 3 characters.")
            if len(description) < 10:
                errors.append("Please enter an informative event description (at least 10 characters).")
            if not venue:
                errors.append("Venue is required.")
            if category not in VALID_CATEGORIES:
                errors.append("Please choose a valid category (Technical, Cultural, or Sports).")
            try:
                capacity = int(capacity_raw)
                if capacity <= 0 or capacity > 10000:
                    errors.append("Capacity must be between 1 and 10,000.")
            except ValueError:
                capacity = 0
                errors.append("Capacity must be a valid whole number.")

            assigned_manager_id = session["user_id"]
            if session["user_role"] == "admin" and selected_manager_id:
                mgr_row = db.execute(
                    "SELECT id FROM users WHERE id = ? AND role IN ('manager', 'admin')",
                    (selected_manager_id,),
                ).fetchone()
                if not mgr_row:
                    errors.append("Please select a valid Event Manager.")
                else:
                    assigned_manager_id = mgr_row["id"]

            uploaded_file = request.files.get("image_file")
            image_path = PRESET_EVENT_IMAGES.get(category, "/static/images/event-technical.png")
            if uploaded_file and uploaded_file.filename:
                saved = save_uploaded_image(uploaded_file, Path(app.config["UPLOAD_DIR"]))
                if not saved:
                    errors.append("Uploaded image must be PNG, JPG, JPEG, WEBP, or GIF.")
                else:
                    image_path = saved
            elif preset_image in PRESET_EVENT_IMAGES.values():
                image_path = preset_image

            if errors:
                for err in errors:
                    flash(err, "danger")
                return render_template("create_event.html", event=request.form, is_edit=False, managers=managers_list)

            status = "approved" if session["user_role"] == "admin" else "pending"
            cur = db.execute(
                """
                INSERT INTO events (
                    title, description, date, time, start_date, end_date, start_time, end_time,
                    venue, category, capacity, image_path, status, manager_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    title,
                    description,
                    duration_data["date"],
                    duration_data["time"],
                    duration_data["start_date"],
                    duration_data["end_date"],
                    duration_data["start_time"],
                    duration_data["end_time"],
                    venue,
                    category,
                    capacity,
                    image_path,
                    status,
                    assigned_manager_id,
                    get_ist_now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            db.commit()

            if status == "approved":
                flash(f"Event '{title}' created and published!", "success")
                return redirect(url_for("event_details", event_id=cur.lastrowid))
            flash(f"Event '{title}' submitted! It will appear publicly once approved by Admin.", "info")
            return redirect(url_for("manager_dashboard"))

        today_iso = get_ist_now().strftime("%Y-%m-%d")
        return render_template(
            "create_event.html",
            event={"start_date": today_iso, "end_date": today_iso, "start_time": "09:00", "end_time": "17:00"},
            is_edit=False,
            managers=managers_list,
        )

    @app.route("/events/<int:event_id>/edit", methods=["GET", "POST"])
    @roles_required("manager", "admin")
    def edit_event(event_id: int):
        db = get_db()
        raw_event = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if not raw_event:
            abort(404)

        event = enrich_event(raw_event)
        if session["user_role"] != "admin" and event["manager_id"] != session["user_id"]:
            flash("You can only edit events that you created.", "danger")
            return redirect(url_for("manager_dashboard"))

        managers_list = (
            db.execute(
                "SELECT id, name, department, role FROM users WHERE role IN ('manager', 'admin') ORDER BY role DESC, name ASC"
            ).fetchall()
            if session["user_role"] == "admin"
            else []
        )

        if request.method == "POST":
            title = request.form.get("title", "").strip()
            description = request.form.get("description", "").strip()
            venue = request.form.get("venue", "").strip()
            category = request.form.get("category", "").strip()
            capacity_raw = request.form.get("capacity", "").strip()
            preset_image = request.form.get("preset_image", "").strip()
            selected_manager_id = request.form.get("manager_id", type=int)

            duration_data, duration_errors = _parse_event_duration_inputs(request.form)
            errors: list[str] = list(duration_errors)
            if len(title) < 3 or len(description) < 10 or not venue:
                errors.append("Please complete all required event fields.")
            if category not in VALID_CATEGORIES:
                errors.append("Invalid category.")

            reg_count = db.execute(
                "SELECT COUNT(*) FROM registrations WHERE event_id = ?", (event_id,)
            ).fetchone()[0]
            try:
                capacity = int(capacity_raw)
                if capacity < max(1, reg_count):
                    errors.append(f"Capacity cannot be less than current registrations ({reg_count}).")
            except ValueError:
                capacity = event["capacity"]
                errors.append("Capacity must be a whole number.")

            assigned_manager_id = event["manager_id"]
            if session["user_role"] == "admin" and selected_manager_id:
                mgr_row = db.execute(
                    "SELECT id FROM users WHERE id = ? AND role IN ('manager', 'admin')",
                    (selected_manager_id,),
                ).fetchone()
                if not mgr_row:
                    errors.append("Please select a valid Event Manager.")
                else:
                    assigned_manager_id = mgr_row["id"]

            image_path = event["image_path"]
            uploaded_file = request.files.get("image_file")
            if uploaded_file and uploaded_file.filename:
                saved = save_uploaded_image(uploaded_file, Path(app.config["UPLOAD_DIR"]))
                if not saved:
                    errors.append("Uploaded image must be PNG, JPG, JPEG, WEBP, or GIF.")
                else:
                    image_path = saved
            elif preset_image in PRESET_EVENT_IMAGES.values():
                image_path = preset_image

            if errors:
                for err in errors:
                    flash(err, "danger")
                merged = dict(event)
                merged.update(request.form)
                return render_template("create_event.html", event=merged, is_edit=True, managers=managers_list)

            db.execute(
                """
                UPDATE events
                SET title = ?, description = ?, date = ?, time = ?, start_date = ?, end_date = ?, start_time = ?, end_time = ?,
                    venue = ?, category = ?, capacity = ?, image_path = ?, manager_id = ?
                WHERE id = ?
                """,
                (
                    title,
                    description,
                    duration_data["date"],
                    duration_data["time"],
                    duration_data["start_date"],
                    duration_data["end_date"],
                    duration_data["start_time"],
                    duration_data["end_time"],
                    venue,
                    category,
                    capacity,
                    image_path,
                    assigned_manager_id,
                    event_id,
                ),
            )
            db.commit()
            flash(f"Event '{title}' updated successfully.", "success")
            return redirect(_dashboard_url_for_role(session["user_role"]))

        return render_template("create_event.html", event=event, is_edit=True, managers=managers_list)

    @app.route("/events/<int:event_id>/delete", methods=["POST"])
    @roles_required("manager", "admin")
    def delete_event(event_id: int):
        db = get_db()
        event = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if not event:
            abort(404)

        if session["user_role"] != "admin" and event["manager_id"] != session["user_id"]:
            flash("You can only delete events that you created.", "danger")
            return redirect(url_for("manager_dashboard"))

        db.execute("DELETE FROM events WHERE id = ?", (event_id,))
        db.commit()
        flash(f"Event '{event['title']}' has been deleted.", "info")
        return redirect(_dashboard_url_for_role(session["user_role"]))

    # ------------------------------------------------------------------
    # 6. Event Registration & QR Code Ticket System
    # ------------------------------------------------------------------
    @app.route("/events/<int:event_id>/register", methods=["GET", "POST"])
    @login_required
    def register_event(event_id: int):
        db = get_db()
        raw_event = db.execute(
            """
            SELECT
                e.*,
                u.name AS manager_name,
                COUNT(r.id) AS registered_count
            FROM events e
            JOIN users u ON u.id = e.manager_id
            LEFT JOIN registrations r ON r.event_id = e.id
            WHERE e.id = ?
            GROUP BY e.id
            """,
            (event_id,),
        ).fetchone()

        if not raw_event:
            abort(404)
        event = enrich_event(raw_event)
        if event["status"] != "approved":
            flash("Registration is only open for approved events.", "warning")
            return redirect(url_for("events"))

        if session.get("user_role") != "student":
            flash("Only student accounts can register for events.", "warning")
            return redirect(url_for("event_details", event_id=event_id))

        student_id = session["user_id"]
        existing = db.execute(
            "SELECT * FROM registrations WHERE student_id = ? AND event_id = ?",
            (student_id, event_id),
        ).fetchone()

        if existing:
            flash("You are already registered for this event. Here is your QR ticket!", "info")
            return redirect(url_for("view_ticket", ticket_id=existing["ticket_id"]))

        if event["lifecycle_status"] == "completed":
            flash("Registration is closed because this event has already been completed.", "warning")
            return redirect(url_for("event_details", event_id=event_id))

        seats_left = max(0, event["capacity"] - event["registered_count"])
        student = db.execute("SELECT * FROM users WHERE id = ?", (student_id,)).fetchone()

        if request.method == "POST":
            if seats_left <= 0:
                flash("Sorry, this event has reached its maximum participant capacity.", "danger")
                return redirect(url_for("event_details", event_id=event_id))

            notes = request.form.get("notes", "").strip()[:200]
            ticket_id = generate_ticket_id(event_id, student_id)
            now_str = get_ist_now().strftime("%Y-%m-%d %H:%M:%S")

            db.execute(
                """
                INSERT INTO registrations (student_id, event_id, ticket_id, registration_date, notes)
                VALUES (?, ?, ?, ?, ?)
                """,
                (student_id, event_id, ticket_id, now_str, notes),
            )
            db.commit()

            generate_qr_code(ticket_id, Path(app.config["QR_DIR"]))
            flash("Registration confirmed! Your unique QR-code ticket is ready.", "success")
            return redirect(url_for("view_ticket", ticket_id=ticket_id))

        return render_template(
            "event_register.html",
            event=event,
            student=student,
            seats_left=seats_left,
        )

    def _fetch_ticket_record(ticket_id: str):
        db = get_db()
        row = db.execute(
            """
            SELECT
                r.id AS registration_id,
                r.ticket_id,
                r.registration_date,
                r.notes,
                r.student_id,
                s.name AS student_name,
                s.email AS student_email,
                s.department AS student_department,
                s.phone AS student_phone,
                e.id AS event_id,
                e.title AS event_title,
                e.description AS event_description,
                e.date,
                e.time,
                e.start_date,
                e.end_date,
                e.start_time,
                e.end_time,
                e.venue,
                e.category,
                e.image_path,
                e.manager_id,
                m.name AS manager_name,
                COALESCE(a.attendance_status, 'registered') AS attendance_status,
                a.check_in_time
            FROM registrations r
            JOIN users s ON s.id = r.student_id
            JOIN events e ON e.id = r.event_id
            JOIN users m ON m.id = e.manager_id
            LEFT JOIN attendance a ON a.registration_id = r.id
            WHERE r.ticket_id = ?
            """,
            (ticket_id,),
        ).fetchone()
        return enrich_event(row) if row else None

    @app.route("/ticket/<ticket_id>")
    @login_required
    def view_ticket(ticket_id: str):
        ticket = _fetch_ticket_record(ticket_id)
        if not ticket:
            abort(404)

        user_id = session["user_id"]
        role = session["user_role"]
        allowed = (
            role == "admin"
            or ticket["student_id"] == user_id
            or (role == "manager" and ticket["manager_id"] == user_id)
        )
        if not allowed:
            flash("You are not authorized to view this ticket.", "danger")
            return redirect(url_for("dashboard_redirect"))

        qr_dir = Path(app.config["QR_DIR"])
        qr_file = qr_dir / f"{ticket_id}.png"
        if not qr_file.exists():
            generate_qr_code(ticket_id, qr_dir)

        return render_template(
            "qr_ticket.html",
            ticket=ticket,
            qr_url=f"/static/qrcodes/{ticket_id}.png",
        )

    @app.route("/ticket/<ticket_id>/download")
    @login_required
    def download_ticket(ticket_id: str):
        ticket = _fetch_ticket_record(ticket_id)
        if not ticket:
            abort(404)

        user_id = session["user_id"]
        role = session["user_role"]
        allowed = (
            role == "admin"
            or ticket["student_id"] == user_id
            or (role == "manager" and ticket["manager_id"] == user_id)
        )
        if not allowed:
            abort(403)

        qr_dir = Path(app.config["QR_DIR"])
        qr_file = qr_dir / f"{ticket_id}.png"
        if not qr_file.exists():
            generate_qr_code(ticket_id, qr_dir)

        pass_buffer = generate_ticket_card_png(dict(ticket), qr_file)
        return send_file(
            pass_buffer,
            mimetype="image/png",
            as_attachment=True,
            download_name=f"Campus_Ticket_{ticket_id}.png",
        )

    # ------------------------------------------------------------------
    # 7. Attendance Verification (QR Scanner & Manual Check-In)
    # ------------------------------------------------------------------
    @app.route("/attendance/verify", methods=["GET", "POST"])
    @roles_required("manager", "admin")
    def verify_attendance():
        db = get_db()
        user_id = session["user_id"]
        role = session["user_role"]
        selected_event_id = request.args.get("event_id", type=int)
        verification_result = None

        if request.method == "POST":
            ticket_code = request.form.get("ticket_id", "")
            action_mode = request.form.get("action_mode", "verify")
            if action_mode == "lookup":
                verification_result = _lookup_ticket_details(ticket_code, user_id, role)
            else:
                verification_result = _verify_ticket_logic(ticket_code, user_id, role)

        event_filter_sql = "WHERE e.status = 'approved'"
        params: list[Any] = []
        if role == "manager":
            event_filter_sql += " AND e.manager_id = ?"
            params.append(user_id)

        raw_managed_events = db.execute(
            f"""
            SELECT
                e.id,
                e.title,
                e.date,
                e.time,
                e.start_date,
                e.end_date,
                e.start_time,
                e.end_time,
                e.venue,
                e.category,
                e.capacity,
                e.status,
                m.name AS manager_name,
                COUNT(r.id) AS registered_count,
                SUM(CASE WHEN a.attendance_status = 'present' THEN 1 ELSE 0 END) AS present_count
            FROM events e
            JOIN users m ON m.id = e.manager_id
            LEFT JOIN registrations r ON r.event_id = e.id
            LEFT JOIN attendance a ON a.registration_id = r.id
            {event_filter_sql}
            GROUP BY e.id
            ORDER BY COALESCE(NULLIF(e.start_date, ''), e.date) ASC
            """,
            params,
        ).fetchall()
        managed_events = [enrich_event(row) for row in raw_managed_events]

        reg_filter_sql = event_filter_sql
        reg_params = list(params)
        if selected_event_id:
            reg_filter_sql += " AND e.id = ?"
            reg_params.append(selected_event_id)

        event_registrations = db.execute(
            f"""
            SELECT
                r.id AS registration_id,
                r.ticket_id,
                r.registration_date,
                s.name AS student_name,
                s.email AS student_email,
                s.department AS student_department,
                e.id AS event_id,
                e.title AS event_title,
                e.category AS event_category,
                e.date AS event_date,
                COALESCE(a.attendance_status, 'registered') AS attendance_status,
                a.check_in_time
            FROM registrations r
            JOIN users s ON s.id = r.student_id
            JOIN events e ON e.id = r.event_id
            LEFT JOIN attendance a ON a.registration_id = r.id
            {reg_filter_sql}
            ORDER BY r.registration_date DESC
            LIMIT 30
            """,
            reg_params,
        ).fetchall()

        recent_checkins = db.execute(
            f"""
            SELECT
                r.ticket_id,
                s.name AS student_name,
                s.department AS student_department,
                e.title AS event_title,
                a.check_in_time,
                v.name AS verified_by_name
            FROM attendance a
            JOIN registrations r ON r.id = a.registration_id
            JOIN users s ON s.id = r.student_id
            JOIN events e ON e.id = r.event_id
            LEFT JOIN users v ON v.id = a.verified_by
            {event_filter_sql} AND a.attendance_status = 'present'
            ORDER BY a.check_in_time DESC
            LIMIT 15
            """,
            params,
        ).fetchall()

        return render_template(
            "attendance_verify.html",
            verification_result=verification_result,
            managed_events=managed_events,
            event_registrations=event_registrations,
            selected_event_id=selected_event_id,
            recent_checkins=recent_checkins,
        )

    @app.route("/api/attendance/scan-image", methods=["POST"])
    @roles_required("manager", "admin")
    def api_scan_qr_image():
        uploaded = request.files.get("qr_image")
        mode = request.form.get("mode", "verify").strip().lower()
        if not uploaded or not uploaded.filename:
            return jsonify(
                {
                    "status": "invalid",
                    "title": "No Image Provided",
                    "message": "Please select a QR code image or Official Event Pass PNG.",
                }
            ), 400

        decoded_text = decode_qr_from_image_bytes(uploaded.read())
        if not decoded_text:
            return jsonify(
                {
                    "status": "invalid",
                    "title": "QR Code Not Detected",
                    "message": "Could not detect a valid QR code in that image. Try uploading the downloaded QR PNG or Official Event Pass PNG.",
                }
            ), 400

        if mode == "lookup":
            result = _lookup_ticket_details(decoded_text, session["user_id"], session["user_role"])
            http_code = 200 if result["status"] == "lookup" else 400
            return jsonify(result), http_code

        result = _verify_ticket_logic(decoded_text, session["user_id"], session["user_role"])
        http_code = 200 if result["status"] in ("valid", "duplicate") else 400
        return jsonify(result), http_code

    @app.route("/api/attendance/lookup", methods=["POST"])
    @roles_required("manager", "admin")
    def api_lookup_attendance():
        payload = request.get_json(silent=True) or {}
        ticket_code = str(payload.get("ticket_id", ""))
        result = _lookup_ticket_details(ticket_code, session["user_id"], session["user_role"])
        http_code = 200 if result["status"] == "lookup" else 400
        return jsonify(result), http_code

    @app.route("/api/attendance/verify", methods=["POST"])
    @roles_required("manager", "admin")
    def api_verify_attendance():
        payload = request.get_json(silent=True) or {}
        ticket_code = str(payload.get("ticket_id", ""))
        result = _verify_ticket_logic(ticket_code, session["user_id"], session["user_role"])
        http_code = 200 if result["status"] in ("valid", "duplicate") else 400
        return jsonify(result), http_code

    @app.route("/attendance/mark/<int:registration_id>", methods=["POST"])
    @roles_required("manager", "admin")
    def mark_attendance_manual(registration_id: int):
        db = get_db()
        reg = db.execute(
            """
            SELECT r.ticket_id, e.manager_id
            FROM registrations r
            JOIN events e ON e.id = r.event_id
            WHERE r.id = ?
            """,
            (registration_id,),
        ).fetchone()
        if not reg:
            abort(404)

        result = _verify_ticket_logic(reg["ticket_id"], session["user_id"], session["user_role"])
        flash_category = "success" if result["status"] == "valid" else "warning"
        flash(result["message"], flash_category)
        return redirect(request.referrer or url_for("manager_dashboard"))

    # ------------------------------------------------------------------
    # 8. Reports, Analytics & CSV Downloads
    # ------------------------------------------------------------------
    @app.route("/reports")
    @roles_required("admin", "manager")
    def reports():
        db = get_db()
        role = session["user_role"]
        manager_scope = session["user_id"] if role == "manager" else None
        prefix = f"manager_{manager_scope}" if manager_scope is not None else "admin"

        analytics = build_analytics_data(db, manager_id=manager_scope)
        charts = generate_report_charts(analytics, Path(app.config["CHARTS_DIR"]), prefix=prefix)

        return render_template(
            "reports.html",
            analytics=analytics,
            charts=charts,
            is_admin=(role == "admin"),
        )

    @app.route("/reports/export/<report_type>")
    @roles_required("admin", "manager")
    def export_report_csv(report_type: str):
        if report_type not in ("events", "registrations", "attendance"):
            abort(404)
        db = get_db()
        manager_scope = session["user_id"] if session["user_role"] == "manager" else None
        analytics = build_analytics_data(db, manager_id=manager_scope)
        csv_text, filename = generate_csv_export(analytics, report_type)

        return Response(
            csv_text,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    # ------------------------------------------------------------------
    # Error Handlers
    # ------------------------------------------------------------------
    @app.errorhandler(404)
    def not_found(error: Any):
        return render_template("error.html", code=404, title="Page Not Found", message="The requested page or ticket does not exist."), 404

    @app.errorhandler(400)
    def bad_request(error: Any):
        return render_template("error.html", code=400, title="Bad Request", message=str(getattr(error, "description", "Invalid request."))), 400

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)
