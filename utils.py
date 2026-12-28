"""Utility helpers for QR tickets, Pillow pass cards, Pandas/Matplotlib reports, and validation."""

from __future__ import annotations

import io
import os
import re
import secrets
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

os.environ.setdefault("MPLCONFIGDIR", os.path.join(tempfile.gettempdir(), "campus_events_mplconfig"))
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import qrcode
from PIL import Image, ImageDraw, ImageFont
from werkzeug.utils import secure_filename

from database import normalize_time_to_24h

IST_TZ = ZoneInfo("Asia/Kolkata")


def _load_real_pandas():
    """Import site-packages pandas safely even if a stray pandas.py sits in sys.prefix."""
    import site
    import sys

    site_dirs = [
        p
        for p in (*site.getsitepackages(), site.getusersitepackages())
        if p and "site-packages" in p
    ]
    orig_path = sys.path[:]
    try:
        sys.path[:] = site_dirs + [p for p in orig_path if p not in site_dirs]
        if "pandas" in sys.modules and not hasattr(sys.modules["pandas"], "DataFrame"):
            del sys.modules["pandas"]
        import pandas as _pd

        return _pd
    finally:
        sys.path[:] = orig_path


pd = _load_real_pandas()

BASE_DIR = Path(__file__).resolve().parent
ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}
EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def is_valid_email(email: str) -> bool:
    """Validate email address format."""
    return bool(email and EMAIL_REGEX.match(email.strip()))


def get_ist_now() -> datetime:
    """Return the current timezone-aware datetime in Asia/Kolkata."""
    return datetime.now(IST_TZ)


def parse_event_datetime(date_str: str, time_str: str) -> datetime | None:
    """Parse an event date ('YYYY-MM-DD') and time string into an Asia/Kolkata datetime."""
    if not date_str:
        return None
    clean_time = normalize_time_to_24h(time_str)
    try:
        naive = datetime.strptime(f"{date_str.strip()} {clean_time}", "%Y-%m-%d %H:%M")
        return naive.replace(tzinfo=IST_TZ)
    except ValueError:
        return None


def format_time_12h(time_str: str) -> str:
    """Format a 24h or raw time string as clean 12-hour time (e.g. '09:00 AM')."""
    clean_24 = normalize_time_to_24h(time_str)
    try:
        return datetime.strptime(clean_24, "%H:%M").strftime("%I:%M %p")
    except ValueError:
        return time_str


def format_date_pretty(date_str: str) -> str:
    """Format 'YYYY-MM-DD' as '22 Dec 2026'."""
    try:
        return datetime.strptime(date_str.strip(), "%Y-%m-%d").strftime("%d %b %Y")
    except ValueError:
        return date_str


def compute_event_lifecycle_status(event_like: Any, now: datetime | None = None) -> str:
    """Automatically determine 'upcoming', 'ongoing', or 'completed' using Asia/Kolkata time."""
    ev = dict(event_like) if not isinstance(event_like, dict) else event_like
    current = now or get_ist_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST_TZ)

    s_date = (ev.get("start_date") or ev.get("date") or "").strip()
    e_date = (ev.get("end_date") or s_date).strip()
    s_time = (ev.get("start_time") or ev.get("time") or "09:00").strip()
    e_time = (ev.get("end_time") or s_time).strip()

    start_dt = parse_event_datetime(s_date, s_time)
    end_dt = parse_event_datetime(e_date, e_time)

    if start_dt is None or end_dt is None:
        return "upcoming"
    if current < start_dt:
        return "upcoming"
    if start_dt <= current <= end_dt:
        return "ongoing"
    return "completed"


def format_event_duration(event_like: Any) -> str:
    """Format complete event start/end duration for display."""
    ev = dict(event_like) if not isinstance(event_like, dict) else event_like
    s_date = (ev.get("start_date") or ev.get("date") or "").strip()
    e_date = (ev.get("end_date") or s_date).strip()
    s_time = format_time_12h(ev.get("start_time") or ev.get("time") or "09:00")
    e_time = format_time_12h(ev.get("end_time") or ev.get("start_time") or ev.get("time") or "17:00")

    if s_date == e_date:
        return f"{format_date_pretty(s_date)} · {s_time} – {e_time}"
    return f"{format_date_pretty(s_date)}, {s_time} – {format_date_pretty(e_date)}, {e_time}"


def enrich_event(row: Any, now: datetime | None = None) -> dict[str, Any]:
    """Convert a SQLite event row into a dict enriched with IST lifecycle status and duration labels."""
    ev = dict(row) if not isinstance(row, dict) else dict(row)
    s_date = (ev.get("start_date") or ev.get("date") or "").strip()
    e_date = (ev.get("end_date") or s_date).strip()
    s_time = normalize_time_to_24h(ev.get("start_time") or ev.get("time") or "09:00")
    e_time = normalize_time_to_24h(ev.get("end_time") or ev.get("time") or "17:00")

    ev["start_date"] = s_date
    ev["end_date"] = e_date
    ev["start_time"] = s_time
    ev["end_time"] = e_time
    ev["start_time_display"] = format_time_12h(s_time)
    ev["end_time_display"] = format_time_12h(e_time)
    ev["duration_label"] = format_event_duration(ev)
    ev["lifecycle_status"] = compute_event_lifecycle_status(ev, now=now)
    return ev


def allowed_image_file(filename: str) -> bool:
    """Check whether an uploaded filename has an allowed image extension."""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS


def save_uploaded_image(file_storage: Any, upload_dir: Path) -> str | None:
    """Persist an uploaded event banner image safely and return its static URL path."""
    if not file_storage or not getattr(file_storage, "filename", ""):
        return None
    filename = secure_filename(file_storage.filename)
    if not allowed_image_file(filename):
        return None

    upload_dir.mkdir(parents=True, exist_ok=True)
    ext = filename.rsplit(".", 1)[1].lower()
    unique_name = f"event_{secrets.token_hex(6)}.{ext}"
    dest = upload_dir / unique_name
    file_storage.save(str(dest))
    return f"/static/uploads/{unique_name}"


def generate_ticket_id(event_id: int, student_id: int) -> str:
    """Generate a unique, tamper-resistant ticket identifier."""
    token = secrets.token_hex(4).upper()
    return f"CE-2026-E{event_id:02d}S{student_id:02d}-{token}"


def generate_qr_code(ticket_id: str, qr_dir: Path | None = None) -> str:
    """Generate and save a QR code PNG encoding the ticket ID; returns static URL path."""
    target_dir = qr_dir or (BASE_DIR / "static" / "qrcodes")
    target_dir.mkdir(parents=True, exist_ok=True)
    qr_file = target_dir / f"{ticket_id}.png"

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=10,
        border=3,
    )
    qr.add_data(ticket_id)
    qr.make(fit=True)

    img = qr.make_image(fill_color="#111827", back_color="#ffffff").convert("RGB")
    img.save(str(qr_file))
    return f"/static/qrcodes/{ticket_id}.png"


def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    """Load a clean TrueType font on Windows/Linux with graceful fallback."""
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def generate_ticket_card_png(ticket: dict[str, Any], qr_path: Path) -> io.BytesIO:
    """Render a branded downloadable PNG pass combining event details and the QR code."""
    width, height = 960, 460
    card = Image.new("RGB", (width, height), "#FAF8F5")
    draw = ImageDraw.Draw(card)

    # Outer border & refined charcoal header band
    draw.rounded_rectangle([16, 16, width - 16, height - 16], radius=22, fill="#FFFFFF", outline="#D6D0C4", width=2)
    draw.rounded_rectangle([32, 32, width - 32, 102], radius=14, fill="#292524")

    font_brand = _load_font(26, bold=True)
    font_sub = _load_font(15, bold=False)
    font_title = _load_font(28, bold=True)
    font_label = _load_font(14, bold=True)
    font_value = _load_font(19, bold=False)
    font_code = _load_font(19, bold=True)

    draw.text((54, 48), "CAMPUSEVENTS  |  OFFICIAL EVENT PASS", fill="#FAF8F5", font=font_brand)
    draw.text((740, 56), ticket.get("category", "EVENT").upper(), fill="#E7DFD3", font=font_label)

    # Event title & details
    title_text = str(ticket.get("event_title", "Campus Event"))[:40]
    draw.text((52, 124), title_text, fill="#1F2421", font=font_title)

    duration_text = ticket.get("duration_label") or format_event_duration(ticket)
    details = [
        ("ATTENDEE", f"{ticket.get('student_name', '')} ({ticket.get('student_department') or 'Student'})"),
        ("SCHEDULE", duration_text),
        ("VENUE", str(ticket.get("venue", ""))),
        ("TICKET ID", str(ticket.get("ticket_id", ""))),
    ]

    y = 180
    for label, value in details:
        draw.text((52, y), label, fill="#8C5A3C", font=font_label)
        val_font = font_code if label == "TICKET ID" else font_value
        draw.text((52, y + 20), value[:48], fill="#292524", font=val_font)
        y += 62

    # Subtle stone dashed divider before QR zone
    for dot_y in range(122, height - 34, 16):
        draw.line([(632, dot_y), (632, min(dot_y + 8, height - 34))], fill="#D6D0C4", width=2)

    # Crisp white QR container with border and nearest-neighbor QR pixels
    draw.rounded_rectangle([660, 120, 912, 372], radius=16, fill="#FFFFFF", outline="#E6E1D6", width=2)
    if qr_path.exists():
        qr_img = Image.open(qr_path).convert("RGB").resize((224, 224), Image.Resampling.NEAREST)
        card.paste(qr_img, (674, 134))

    draw.text((688, 382), "Scan at venue entrance", fill="#57534E", font=font_sub)

    buffer = io.BytesIO()
    card.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer


def decode_qr_from_image_bytes(image_bytes: bytes) -> str | None:
    """Decode a QR code from uploaded image bytes (supports raw QR PNGs and Official Event Pass PNGs)."""
    if not image_bytes:
        return None
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None

    try:
        pil_img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        return None

    arr = np.array(pil_img)
    bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    h, w = bgr.shape[:2]
    detector = cv2.QRCodeDetector()

    # Candidate regions: full image + right half (Official Event Pass QR zone) + top/bottom halves
    candidates = [bgr]
    if w > 300:
        candidates.append(bgr[:, int(w * 0.52):])
        candidates.append(bgr[:, :int(w * 0.55)])

    for region in candidates:
        text, _, _ = detector.detectAndDecode(region)
        if text and text.strip():
            return text.strip()

        gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
        _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        for variant in (gray, thresh):
            text, _, _ = detector.detectAndDecode(variant)
            if text and text.strip():
                return text.strip()

        # Try 2x nearest-neighbor upscale for smaller QR regions inside screenshots/cards
        upscaled = cv2.resize(thresh, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_NEAREST)
        text, _, _ = detector.detectAndDecode(upscaled)
        if text and text.strip():
            return text.strip()

    return None


def build_analytics_data(conn: Any, manager_id: int | None = None) -> dict[str, Any]:
    """Compute event, lifecycle, registration, and attendance analytics using Pandas."""
    params: tuple[Any, ...] = ()
    where_clause = ""
    if manager_id is not None:
        where_clause = "WHERE e.manager_id = ?"
        params = (manager_id,)

    events_df = pd.read_sql_query(
        f"""
        SELECT
            e.id,
            e.title,
            e.category,
            e.date,
            e.time,
            e.start_date,
            e.end_date,
            e.start_time,
            e.end_time,
            e.venue,
            e.capacity,
            e.status,
            u.name AS manager_name
        FROM events e
        JOIN users u ON u.id = e.manager_id
        {where_clause}
        ORDER BY COALESCE(NULLIF(e.start_date, ''), e.date) ASC
        """,
        conn,
        params=params,
    )

    reg_df = pd.read_sql_query(
        f"""
        SELECT
            r.id AS registration_id,
            r.student_id,
            r.event_id,
            r.ticket_id,
            r.registration_date,
            e.title AS event_title,
            e.category,
            e.date,
            e.start_date,
            e.end_date,
            e.start_time,
            e.end_time,
            e.capacity,
            e.status AS event_status,
            s.name AS student_name,
            s.email AS student_email,
            s.department AS student_department,
            COALESCE(a.attendance_status, 'absent') AS attendance_status,
            COALESCE(a.check_in_time, '') AS check_in_time
        FROM registrations r
        JOIN events e ON e.id = r.event_id
        JOIN users s ON s.id = r.student_id
        LEFT JOIN attendance a ON a.registration_id = r.id
        {where_clause}
        ORDER BY r.registration_date DESC
        """,
        conn,
        params=params,
    )

    now_ist = get_ist_now()
    total_events = int(len(events_df))
    approved_events = int((events_df["status"] == "approved").sum()) if total_events else 0
    pending_events = int((events_df["status"] == "pending").sum()) if total_events else 0
    total_registrations = int(len(reg_df))
    unique_students = int(reg_df["student_id"].nunique()) if total_registrations else 0
    present_count = int((reg_df["attendance_status"] == "present").sum()) if total_registrations else 0
    absent_count = int(total_registrations - present_count)
    attendance_rate = round((present_count / total_registrations) * 100, 1) if total_registrations else 0.0

    event_rows: list[dict[str, Any]] = []
    upcoming_events = 0
    ongoing_events = 0
    completed_events = 0

    if total_events > 0:
        if total_registrations > 0:
            reg_grouped = (
                reg_df.groupby("event_id")
                .agg(
                    registrations=("registration_id", "count"),
                    present=("attendance_status", lambda s: int((s == "present").sum())),
                )
                .reset_index()
            )
            merged = events_df.merge(reg_grouped, left_on="id", right_on="event_id", how="left")
        else:
            merged = events_df.copy()
            merged["registrations"] = 0
            merged["present"] = 0

        merged["registrations"] = merged["registrations"].fillna(0).astype(int)
        merged["present"] = merged["present"].fillna(0).astype(int)
        merged["absent"] = merged["registrations"] - merged["present"]
        merged["occupancy_pct"] = (merged["registrations"] / merged["capacity"] * 100).round(1)
        merged["attendance_pct"] = merged.apply(
            lambda row: round((row["present"] / row["registrations"]) * 100, 1)
            if row["registrations"] > 0
            else 0.0,
            axis=1,
        )

        raw_rows = merged.to_dict(orient="records")
        for row in raw_rows:
            enriched = enrich_event(row, now=now_ist)
            if enriched["status"] == "approved":
                if enriched["lifecycle_status"] == "upcoming":
                    upcoming_events += 1
                elif enriched["lifecycle_status"] == "ongoing":
                    ongoing_events += 1
                else:
                    completed_events += 1
            event_rows.append(enriched)

    category_summary: list[dict[str, Any]] = []
    for cat in ("Technical", "Cultural", "Sports"):
        cat_rows = [r for r in event_rows if r["category"] == cat]
        cat_regs = int((reg_df["category"] == cat).sum()) if total_registrations else 0
        cat_present = (
            int(((reg_df["category"] == cat) & (reg_df["attendance_status"] == "present")).sum())
            if total_registrations
            else 0
        )
        category_summary.append(
            {
                "category": cat,
                "events": len(cat_rows),
                "upcoming": sum(1 for r in cat_rows if r["status"] == "approved" and r["lifecycle_status"] == "upcoming"),
                "ongoing": sum(1 for r in cat_rows if r["status"] == "approved" and r["lifecycle_status"] == "ongoing"),
                "completed": sum(1 for r in cat_rows if r["status"] == "approved" and r["lifecycle_status"] == "completed"),
                "registrations": cat_regs,
                "present": cat_present,
            }
        )

    return {
        "total_events": total_events,
        "approved_events": approved_events,
        "pending_events": pending_events,
        "upcoming_events": upcoming_events,
        "ongoing_events": ongoing_events,
        "completed_events": completed_events,
        "total_registrations": total_registrations,
        "unique_students": unique_students,
        "present_count": present_count,
        "absent_count": absent_count,
        "attendance_rate": attendance_rate,
        "event_rows": event_rows,
        "category_summary": category_summary,
        "events_df": events_df,
        "reg_df": reg_df,
    }


def generate_report_charts(
    analytics: dict[str, Any],
    charts_dir: Path,
    prefix: str = "admin",
) -> dict[str, str]:
    """Generate clean, minimal, neutral-themed Matplotlib charts from analytics data."""
    from matplotlib.ticker import MaxNLocator

    charts_dir.mkdir(parents=True, exist_ok=True)

    bg_color = "#FFFFFF"
    text_color = "#1F2421"
    muted_color = "#57534E"
    grid_color = "#EAE4DA"

    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "text.color": text_color,
            "axes.labelcolor": muted_color,
            "xtick.color": muted_color,
            "ytick.color": muted_color,
        }
    )

    def _clean_axes(ax: Any, grid_axis: str = "y") -> None:
        ax.set_facecolor(bg_color)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
        for spine in ("bottom", "left"):
            ax.spines[spine].set_color("#D6D0C4")
            ax.spines[spine].set_linewidth(0.9)
        ax.grid(axis=grid_axis, color=grid_color, linestyle="-", linewidth=0.8)
        ax.set_axisbelow(True)

    # ------------------------------------------------------------------
    # Chart 1: Event-Wise Registrations vs Attendance (Horizontal Bar Chart)
    # ------------------------------------------------------------------
    chart1_name = f"{prefix}_event_attendance.png"
    chart1_path = charts_dir / chart1_name

    approved_rows = [r for r in analytics["event_rows"] if r["status"] == "approved"]
    fig_h = max(4.2, min(9.5, 0.52 * len(approved_rows) + 1.6)) if approved_rows else 3.8
    fig, ax = plt.subplots(figsize=(10.0, fig_h), facecolor=bg_color)
    _clean_axes(ax, grid_axis="x")

    if approved_rows:
        # Show top-to-bottom in chronological order
        ordered = list(reversed(approved_rows))
        labels = [
            (r["title"][:30] + "...") if len(r["title"]) > 33 else r["title"]
            for r in ordered
        ]
        regs = [int(r["registrations"]) for r in ordered]
        present = [int(r["present"]) for r in ordered]
        y = list(range(len(labels)))
        bar_h = 0.36

        bars_reg = ax.barh(
            [i + bar_h / 2 for i in y],
            regs,
            height=bar_h,
            label="Total Registrations",
            color="#292524",
            edgecolor="none",
        )
        bars_att = ax.barh(
            [i - bar_h / 2 for i in y],
            present,
            height=bar_h,
            label="Verified Attendance (Present)",
            color="#3F6251",
            edgecolor="none",
        )

        max_val = max(max(regs, default=0), max(present, default=0), 1)
        ax.set_xlim(0, max_val * 1.18 + 0.5)
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))
        ax.set_yticks(y)
        ax.set_yticklabels(labels, fontsize=9.5)
        ax.set_xlabel("Number of Students", fontsize=10, labelpad=8)
        ax.set_title(
            "Event-Wise Student Registrations vs Attendance",
            fontsize=13,
            fontweight="bold",
            pad=32,
            loc="left",
            color=text_color,
        )

        offset = max(0.08, max_val * 0.018)
        for bar in bars_reg:
            val = int(bar.get_width())
            ax.text(
                val + offset,
                bar.get_y() + bar.get_height() / 2,
                str(val),
                va="center",
                ha="left",
                fontsize=8.8,
                fontweight="bold",
                color="#292524",
            )
        for bar in bars_att:
            val = int(bar.get_width())
            ax.text(
                val + offset,
                bar.get_y() + bar.get_height() / 2,
                str(val),
                va="center",
                ha="left",
                fontsize=8.8,
                fontweight="bold",
                color="#3F6251",
            )

        ax.legend(
            loc="lower left",
            bbox_to_anchor=(0.0, 1.01),
            ncol=2,
            frameon=False,
            fontsize=9.5,
        )
    else:
        ax.text(0.5, 0.5, "No approved event registration data available yet", ha="center", va="center", fontsize=11, color=muted_color)
        ax.axis("off")

    fig.tight_layout()
    fig.savefig(str(chart1_path), dpi=150, facecolor=bg_color)
    plt.close(fig)

    # ------------------------------------------------------------------
    # Chart 2: Category-Wise Registrations & Attendance (Simple Grouped Bar)
    # ------------------------------------------------------------------
    chart2_name = f"{prefix}_breakdown.png"
    chart2_path = charts_dir / chart2_name

    fig, ax = plt.subplots(figsize=(6.4, 4.4), facecolor=bg_color)
    _clean_axes(ax, grid_axis="y")

    cat_summary = analytics["category_summary"]
    cat_names = [c["category"] for c in cat_summary]
    cat_regs = [int(c["registrations"]) for c in cat_summary]
    cat_att = [int(c["present"]) for c in cat_summary]

    if sum(cat_regs) > 0 or sum(int(c["events"]) for c in cat_summary) > 0:
        cx = list(range(len(cat_names)))
        bw = 0.34
        bars_c_reg = ax.bar([i - bw / 2 for i in cx], cat_regs, width=bw, label="Registrations", color="#8C5A3C")
        bars_c_att = ax.bar([i + bw / 2 for i in cx], cat_att, width=bw, label="Attendance", color="#3F6251")

        max_c = max(max(cat_regs, default=0), max(cat_att, default=0), 1)
        ax.set_ylim(0, max_c * 1.24 + 0.6)
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
        ax.set_xticks(cx)
        ax.set_xticklabels(cat_names, fontsize=10.5, fontweight="bold")
        ax.set_ylabel("Number of Students", fontsize=10, labelpad=8)
        ax.set_title(
            "Registrations & Attendance by Category",
            fontsize=12.5,
            fontweight="bold",
            pad=32,
            loc="left",
            color=text_color,
        )

        v_offset = max(0.12, max_c * 0.025)
        for bar in (*bars_c_reg, *bars_c_att):
            val = int(bar.get_height())
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                val + v_offset,
                str(val),
                ha="center",
                va="bottom",
                fontsize=9.5,
                fontweight="bold",
                color=text_color,
            )

        ax.legend(
            loc="lower left",
            bbox_to_anchor=(0.0, 1.01),
            ncol=2,
            frameon=False,
            fontsize=9.5,
        )
    else:
        ax.text(0.5, 0.5, "No category registration data yet", ha="center", va="center", fontsize=11, color=muted_color)
        ax.axis("off")

    fig.tight_layout()
    fig.savefig(str(chart2_path), dpi=150, facecolor=bg_color)
    plt.close(fig)

    # ------------------------------------------------------------------
    # Chart 3: Approved Events by Status (Clean Pie Chart, zero text clipping)
    # ------------------------------------------------------------------
    chart3_name = f"{prefix}_status_chart.png"
    chart3_path = charts_dir / chart3_name

    fig, ax = plt.subplots(figsize=(6.4, 4.4), facecolor=bg_color)
    ax.set_facecolor(bg_color)

    lifecycle_counts = [
        int(analytics["upcoming_events"]),
        int(analytics["ongoing_events"]),
        int(analytics["completed_events"]),
    ]
    lifecycle_labels = ["Upcoming", "Ongoing", "Completed"]
    lifecycle_colors = ["#B68D40", "#3F6251", "#78716C"]

    total_approved_lifecycle = sum(lifecycle_counts)
    if total_approved_lifecycle > 0:
        non_zero = [
            (c, l, col)
            for c, l, col in zip(lifecycle_counts, lifecycle_labels, lifecycle_colors)
            if c > 0
        ]
        counts = [x[0] for x in non_zero]
        legend_labels = [
            f"{x[1]}: {x[0]} ({(x[0] / total_approved_lifecycle * 100):.0f}%)"
            for x in non_zero
        ]

        wedges, _, autotexts = ax.pie(
            counts,
            labels=None,
            autopct="%1.0f%%",
            pctdistance=0.62,
            startangle=90,
            colors=[x[2] for x in non_zero],
            wedgeprops={"edgecolor": "#FFFFFF", "linewidth": 2.2},
            textprops={"color": "#FFFFFF", "fontsize": 10.5, "fontweight": "bold"},
        )
        ax.set_title(
            "Approved Events by Status",
            fontsize=12.5,
            fontweight="bold",
            pad=14,
            loc="left",
            color=text_color,
        )
        ax.legend(
            wedges,
            legend_labels,
            loc="lower center",
            bbox_to_anchor=(0.5, -0.14),
            ncol=len(non_zero),
            frameon=False,
            fontsize=9.2,
        )
        ax.axis("equal")
    else:
        ax.text(0.5, 0.5, "No approved events yet", ha="center", va="center", fontsize=11, color=muted_color)
        ax.axis("off")

    fig.tight_layout()
    fig.savefig(str(chart3_path), dpi=150, facecolor=bg_color)
    plt.close(fig)

    return {
        "event_attendance_chart": f"/static/charts/{chart1_name}",
        "breakdown_chart": f"/static/charts/{chart2_name}",
        "status_chart": f"/static/charts/{chart3_name}",
    }


def generate_csv_export(analytics: dict[str, Any], report_type: str) -> tuple[str, str]:
    """Build CSV text and suggested filename for a given report type using Pandas."""
    if report_type == "events":
        cols = [
            "id", "title", "category", "start_date", "end_date", "start_time", "end_time",
            "venue", "capacity", "status", "lifecycle_status", "manager_name",
            "registrations", "present", "absent", "occupancy_pct", "attendance_pct",
        ]
        df = pd.DataFrame(analytics["event_rows"])
        if df.empty:
            df = pd.DataFrame(columns=cols)
        else:
            existing_cols = [c for c in cols if c in df.columns]
            df = df[existing_cols]
        return df.to_csv(index=False), "campus_events_summary.csv"

    if report_type == "attendance":
        reg_df = analytics["reg_df"]
        cols = ["ticket_id", "event_title", "category", "date", "student_name", "student_email", "student_department", "attendance_status", "check_in_time"]
        df = reg_df[cols] if not reg_df.empty else pd.DataFrame(columns=cols)
        return df.to_csv(index=False), "campus_attendance_report.csv"

    # Default: registrations full report
    reg_df = analytics["reg_df"]
    cols = ["registration_id", "ticket_id", "event_title", "category", "date", "student_name", "student_email", "student_department", "registration_date", "attendance_status", "check_in_time"]
    df = reg_df[cols] if not reg_df.empty else pd.DataFrame(columns=cols)
    return df.to_csv(index=False), "campus_registrations_report.csv"
