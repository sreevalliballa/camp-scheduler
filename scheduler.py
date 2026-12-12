"""
Community Health Screening Camp Scheduler - core logic.
The website AND the callbot both call these same functions.
"""
import sqlite3
from datetime import datetime, timedelta, date, timezone

DB_FILE = "camp.db"


def get_conn():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    """Create all tables (safe to run many times)."""
    conn = get_conn()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS camps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        location TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS slots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        camp_id INTEGER NOT NULL REFERENCES camps(id),
        slot_date TEXT NOT NULL,      -- YYYY-MM-DD
        slot_time TEXT NOT NULL,      -- HH:MM
        capacity INTEGER NOT NULL,
        booked INTEGER NOT NULL DEFAULT 0,
        UNIQUE (camp_id, slot_date, slot_time)
    );

    CREATE TABLE IF NOT EXISTS patients (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        phone TEXT NOT NULL UNIQUE,
        age INTEGER,
        language TEXT DEFAULT 'English'
    );

    CREATE TABLE IF NOT EXISTS bookings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(id),
        slot_id INTEGER NOT NULL REFERENCES slots(id),
        status TEXT NOT NULL DEFAULT 'booked',  -- booked / confirmed / cancelled
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS scheduled_calls (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(id),
        call_type TEXT NOT NULL,        -- 'booking' or 'reminder'
        call_date TEXT NOT NULL,        -- YYYY-MM-DD, India time
        call_time TEXT NOT NULL,        -- HH:MM, India time
        status TEXT NOT NULL DEFAULT 'scheduled',  -- scheduled / in_progress / done / failed / cancelled
        attempts INTEGER NOT NULL DEFAULT 0,
        outcome TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS call_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        patient_id INTEGER NOT NULL REFERENCES patients(id),
        call_type TEXT NOT NULL,   -- 'booking' or 'reminder'
        outcome TEXT NOT NULL,     -- 'booked', 'no_answer', 'busy', 'confirmed', 'rescheduled'...
        notes TEXT,
        created_at TEXT NOT NULL
    );
    """)
    conn.commit()
    conn.close()


# ---------- CAMPS AND SLOTS ----------

def create_camp(name, location, start_date, end_date,
                day_start="09:00", day_end="13:00",
                slot_minutes=30, capacity=3):
    """
    Create a camp and auto-generate its slots.
    Dates are 'YYYY-MM-DD'. Example: 09:00-13:00 with 30 min slots = 8 slots per day.
    """
    d0 = datetime.strptime(start_date, "%Y-%m-%d").date()
    d1 = datetime.strptime(end_date, "%Y-%m-%d").date()
    if d1 < d0:
        raise ValueError("end_date is before start_date")

    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO camps (name, location, start_date, end_date) VALUES (?,?,?,?)",
        (name, location, start_date, end_date))
    camp_id = cur.lastrowid

    day = d0
    while day <= d1:
        t = datetime.strptime(day_start, "%H:%M")
        t_end = datetime.strptime(day_end, "%H:%M")
        while t < t_end:
            conn.execute(
                "INSERT INTO slots (camp_id, slot_date, slot_time, capacity) VALUES (?,?,?,?)",
                (camp_id, day.isoformat(), t.strftime("%H:%M"), capacity))
            t += timedelta(minutes=slot_minutes)
        day += timedelta(days=1)

    conn.commit()
    conn.close()
    return camp_id


def get_open_slots(camp_id, slot_date=None):
    """List slots that still have space. Optionally filter by one date."""
    conn = get_conn()
    query = "SELECT * FROM slots WHERE camp_id=? AND booked < capacity"
    params = [camp_id]
    if slot_date:
        query += " AND slot_date=?"
        params.append(slot_date)
    query += " ORDER BY slot_date, slot_time"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------- PATIENTS ----------

def register_patient(name, phone, age=None, language="English"):
    """Add a patient. If the phone already exists, return the existing patient id."""
    conn = get_conn()
    existing = conn.execute("SELECT id FROM patients WHERE phone=?", (phone,)).fetchone()
    if existing:
        conn.close()
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO patients (name, phone, age, language) VALUES (?,?,?,?)",
        (name, phone, age, language))
    conn.commit()
    pid = cur.lastrowid
    conn.close()
    return pid


def get_patient_by_phone(phone):
    conn = get_conn()
    row = conn.execute("SELECT * FROM patients WHERE phone=?", (phone,)).fetchone()
    conn.close()
    return dict(row) if row else None


# ---------- BOOKING ----------

def get_active_booking(patient_id):
    """A patient can have only one active booking at a time."""
    conn = get_conn()
    row = conn.execute("""
        SELECT b.id AS booking_id, b.status, s.id AS slot_id, s.slot_date, s.slot_time
        FROM bookings b JOIN slots s ON s.id = b.slot_id
        WHERE b.patient_id=? AND b.status IN ('booked','confirmed')
    """, (patient_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def book_slot(patient_id, slot_id):
    """
    Book a slot. Returns (True, message) or (False, reason).
    The UPDATE only works if the slot still has space, so two people
    can never take the last seat at the same time.
    """
    if get_active_booking(patient_id):
        return False, "Patient already has an active booking. Cancel it first."

    conn = get_conn()
    try:
        cur = conn.execute(
            "UPDATE slots SET booked = booked + 1 WHERE id=? AND booked < capacity",
            (slot_id,))
        if cur.rowcount == 0:
            conn.rollback()
            return False, "Slot is full or does not exist."
        conn.execute(
            "INSERT INTO bookings (patient_id, slot_id, status, created_at) VALUES (?,?,?,?)",
            (patient_id, slot_id, "booked", datetime.now().isoformat(timespec="seconds")))
        conn.commit()
        return True, "Booked."
    except Exception as e:
        conn.rollback()
        return False, f"Error: {e}"
    finally:
        conn.close()


def cancel_booking(patient_id):
    """Cancel the patient's active booking and free the slot."""
    active = get_active_booking(patient_id)
    if not active:
        return False, "No active booking."
    conn = get_conn()
    conn.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (active["booking_id"],))
    conn.execute("UPDATE slots SET booked = booked - 1 WHERE id=?", (active["slot_id"],))
    conn.commit()
    conn.close()
    return True, "Cancelled."


def reschedule(patient_id, new_slot_id):
    """Move a patient to a new slot. Keeps the old booking if the new slot fails."""
    old = get_active_booking(patient_id)
    if not old:
        return book_slot(patient_id, new_slot_id)
    cancel_booking(patient_id)
    ok, msg = book_slot(patient_id, new_slot_id)
    if not ok:
        book_slot(patient_id, old["slot_id"])  # put them back
        return False, f"Could not reschedule: {msg} (old booking kept)"
    return True, "Rescheduled."


def confirm_booking(patient_id):
    """Mark booking as confirmed (used after the reminder call)."""
    active = get_active_booking(patient_id)
    if not active:
        return False, "No active booking."
    conn = get_conn()
    conn.execute("UPDATE bookings SET status='confirmed' WHERE id=?", (active["booking_id"],))
    conn.commit()
    conn.close()
    return True, "Confirmed."


# ---------- REMINDERS AND LOGS ----------

def get_bookings_for_date(slot_date):
    """Everyone booked on a date. The reminder callbot uses this with (today + 1)."""
    conn = get_conn()
    rows = conn.execute("""
        SELECT p.id AS patient_id, p.name, p.phone, p.language,
               s.slot_date, s.slot_time, b.status
        FROM bookings b
        JOIN patients p ON p.id = b.patient_id
        JOIN slots s ON s.id = b.slot_id
        WHERE s.slot_date=? AND b.status IN ('booked','confirmed')
        ORDER BY s.slot_time
    """, (slot_date,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_tomorrows_reminders():
    tomorrow = (now_ist().date() + timedelta(days=1)).isoformat()
    return get_bookings_for_date(tomorrow)


def log_call(patient_id, call_type, outcome, notes=""):
    conn = get_conn()
    conn.execute(
        "INSERT INTO call_log (patient_id, call_type, outcome, notes, created_at) VALUES (?,?,?,?,?)",
        (patient_id, call_type, outcome, notes, datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()


def camp_summary(camp_id):
    """Numbers for the organizer dashboard."""
    conn = get_conn()
    row = conn.execute(
        "SELECT SUM(capacity) AS total, SUM(booked) AS booked FROM slots WHERE camp_id=?",
        (camp_id,)).fetchone()
    conn.close()
    total, booked = row["total"] or 0, row["booked"] or 0
    return {"total_seats": total, "booked": booked, "free": total - booked}


# ---------- ADMIN: WHO IS REGISTERED ----------

def get_all_patients():
    """Everyone registered, newest first, with their active booking if they have one."""
    conn = get_conn()
    rows = conn.execute("""
        SELECT p.id AS patient_id, p.name, p.phone, p.age, p.language,
               s.slot_date, s.slot_time, b.status
        FROM patients p
        LEFT JOIN bookings b ON b.patient_id = p.id AND b.status IN ('booked','confirmed')
        LEFT JOIN slots s ON s.id = b.slot_id
        ORDER BY p.id DESC
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_unbooked_patients():
    """Registered people with no active booking. The booking callbot will call these."""
    return [p for p in get_all_patients() if not p["slot_date"]]


# ---------- SCHEDULED CALLS (the callbot only calls what is in here) ----------

IST = timezone(timedelta(hours=5, minutes=30))   # India time, no daylight saving


def now_ist():
    """Current India time as a plain datetime. Codespaces runs in UTC, so never use datetime.now()."""
    return datetime.now(IST).replace(tzinfo=None)


def check_call_time(call_date, call_time):
    """Is this a real date and time that has not already passed?"""
    try:
        when = datetime.strptime(f"{call_date} {call_time}", "%Y-%m-%d %H:%M")
    except ValueError:
        return False, "Pick a valid date and time."
    if when < now_ist() - timedelta(minutes=1):
        return False, "That date and time has already passed (India time)."
    return True, ""


def schedule_call(patient_id, call_type, call_date, call_time):
    """Add one call to the queue. Returns (True, message) or (False, reason)."""
    if call_type == "reminder" and not get_active_booking(patient_id):
        return False, "has no booking, so there is nothing to remind them about."
    conn = get_conn()
    dup = conn.execute("""
        SELECT 1 FROM scheduled_calls
        WHERE patient_id=? AND call_type=? AND call_date=? AND call_time=? AND status='scheduled'
    """, (patient_id, call_type, call_date, call_time)).fetchone()
    if dup:
        conn.close()
        return False, "is already scheduled for that time."
    conn.execute(
        "INSERT INTO scheduled_calls (patient_id, call_type, call_date, call_time, created_at) VALUES (?,?,?,?,?)",
        (patient_id, call_type, call_date, call_time, now_ist().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()
    return True, "Scheduled."


def get_scheduled_calls(limit=100):
    """For the admin page: upcoming calls first (soonest first), then finished ones (newest first)."""
    conn = get_conn()
    rows = conn.execute("""
        SELECT c.id, c.call_type, c.call_date, c.call_time, c.status, c.attempts, c.outcome,
               p.name, p.phone
        FROM scheduled_calls c JOIN patients p ON p.id = c.patient_id
        ORDER BY CASE c.status WHEN 'scheduled' THEN 0 ELSE 1 END,
                 CASE c.status WHEN 'scheduled' THEN c.call_date || ' ' || c.call_time END ASC,
                 c.call_date DESC, c.call_time DESC
        LIMIT ?
    """, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def cancel_scheduled_call(call_id):
    """Cancel a call that has not started yet."""
    conn = get_conn()
    cur = conn.execute(
        "UPDATE scheduled_calls SET status='cancelled' WHERE id=? AND status='scheduled'", (call_id,))
    conn.commit()
    conn.close()
    if cur.rowcount == 0:
        return False, "Only upcoming calls can be cancelled."
    return True, "Call cancelled."


def get_due_calls():
    """Calls whose date and time have arrived and that have not started. The calling script uses this."""
    now = now_ist().strftime("%Y-%m-%d %H:%M")
    conn = get_conn()
    rows = conn.execute("""
        SELECT c.id, c.patient_id, c.call_type, c.call_date, c.call_time,
               p.name, p.phone, p.language
        FROM scheduled_calls c JOIN patients p ON p.id = c.patient_id
        WHERE c.status='scheduled' AND (c.call_date || ' ' || c.call_time) <= ?
        ORDER BY c.call_date, c.call_time
    """, (now,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def claim_call(call_id):
    """Mark a call as in progress. Returns False if someone else already took it, so no double calls."""
    conn = get_conn()
    cur = conn.execute(
        "UPDATE scheduled_calls SET status='in_progress', attempts=attempts+1 WHERE id=? AND status='scheduled'",
        (call_id,))
    conn.commit()
    conn.close()
    return cur.rowcount == 1


def release_call(call_id):
    """Put a call that never actually rang back to 'scheduled' so it can be tried again."""
    conn = get_conn()
    conn.execute("UPDATE scheduled_calls SET status='scheduled', outcome=NULL WHERE id=? AND status='in_progress'",
                 (call_id,))
    conn.commit()
    conn.close()


def finish_scheduled_call(call_id, status, outcome=""):
    """Record how a call ended. status: done / failed."""
    conn = get_conn()
    conn.execute("UPDATE scheduled_calls SET status=?, outcome=? WHERE id=?", (status, outcome, call_id))
    conn.commit()
    conn.close()


# ---------- LANGUAGES: only these three are supported ----------

LANGUAGES = ("English", "Telugu", "Kannada")


def clean_language(value):
    """Anything that is not English, Telugu or Kannada becomes English."""
    return value if value in LANGUAGES else "English"
