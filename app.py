"""
Camp Scheduler website.
Run:  python app.py
Public page:  /          (patients book here)
Organizer:    /admin     (asks for password)
"""
import hmac
import os
import re
from functools import wraps

from dotenv import load_dotenv
from flask import (Flask, render_template, request, redirect,
                   url_for, Response, flash, session)

import scheduler as s

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("SECRET_KEY is missing. Add SECRET_KEY=<random text> to your .env file.")
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"   # stops other websites sending requests as you

s.init_db()


# ---------- helpers ----------

def clean_phone(raw):
    """Turn '98450 12345' into '+919845012345'. Return None if it looks wrong."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    return None


def latest_camp():
    conn = s.get_conn()
    row = conn.execute("SELECT * FROM camps ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return dict(row) if row else None


def group_by_date(slots):
    grouped = {}
    for sl in slots:
        grouped.setdefault(sl["slot_date"], []).append(sl)
    return grouped


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("is_admin"):
        return redirect(url_for("admin"))
    if request.method == "POST":
        user = request.form.get("username", "")
        pw = request.form.get("password", "")
        if ADMIN_PASSWORD == "":
            flash("The admin password is not set on the server (ADMIN_PASSWORD in .env).")
        elif (hmac.compare_digest(user.encode(), ADMIN_USER.encode())
              and hmac.compare_digest(pw.encode(), ADMIN_PASSWORD.encode())):
            session["is_admin"] = True
            return redirect(url_for("admin"))
        else:
            flash("Wrong username or password.")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("is_admin", None)
    flash("You are logged out.")
    return redirect(url_for("home"))


# ---------- patient pages ----------

@app.route("/")
def home():
    camp = latest_camp()
    if not camp:
        return render_template("home.html", camp=None, grouped={})
    grouped = group_by_date(s.get_open_slots(camp["id"]))
    return render_template("home.html", camp=camp, grouped=grouped)


@app.route("/book", methods=["POST"])
def book():
    name = request.form.get("name", "").strip()
    phone = clean_phone(request.form.get("phone"))
    age = request.form.get("age", "").strip()
    language = s.clean_language(request.form.get("language", "English"))
    slot_id = request.form.get("slot_id")

    if not name or not slot_id:
        flash("Please enter your name and pick a slot.")
        return redirect(url_for("home"))
    if not phone:
        flash("Phone number looks wrong. Enter 10 digits.")
        return redirect(url_for("home"))
    if age and not age.isdigit():
        flash("Age must be a number.")
        return redirect(url_for("home"))

    pid = s.register_patient(name, phone, int(age) if age else None, language)
    ok, msg = s.book_slot(pid, int(slot_id))
    if not ok:
        flash(msg)
        return redirect(url_for("home"))
    s.log_call(pid, "booking", "booked_via_website", "")
    session["patient_id"] = pid
    return redirect(url_for("success"))


@app.route("/success")
def success():
    patient_id = session.get("patient_id")
    booking = s.get_active_booking(patient_id) if patient_id else None
    return render_template("success.html", booking=booking)


# ---------- organizer pages ----------

@app.route("/admin")
@admin_required
def admin():
    camp = latest_camp()
    summary = s.camp_summary(camp["id"]) if camp else None

    conn = s.get_conn()
    bookings = conn.execute("""
        SELECT p.id AS patient_id, p.name, p.phone, p.language,
               sl.slot_date, sl.slot_time, b.status
        FROM bookings b
        JOIN patients p ON p.id = b.patient_id
        JOIN slots sl ON sl.id = b.slot_id
        WHERE b.status IN ('booked','confirmed')
        ORDER BY sl.slot_date, sl.slot_time
    """).fetchall()
    calls = conn.execute("""
        SELECT p.name, c.call_type, c.outcome, c.notes, c.created_at
        FROM call_log c JOIN patients p ON p.id = c.patient_id
        ORDER BY c.id DESC LIMIT 30
    """).fetchall()
    conn.close()
    people = s.get_all_patients()
    waiting = len([x for x in people if not x["slot_date"]])
    return render_template("admin.html", camp=camp, summary=summary,
                           bookings=bookings, calls=calls,
                           people=people, waiting=waiting,
                           scheduled=s.get_scheduled_calls())


@app.route("/admin/create-camp", methods=["POST"])
@admin_required
def create_camp():
    f = request.form
    try:
        s.create_camp(f["name"], f["location"], f["start_date"], f["end_date"],
                      f.get("day_start", "09:00"), f.get("day_end", "13:00"),
                      int(f.get("slot_minutes", 30)), int(f.get("capacity", 3)))
        flash("Camp created.")
    except Exception as e:
        flash(f"Could not create camp: {e}")
    return redirect(url_for("admin"))


@app.route("/admin/cancel/<int:patient_id>", methods=["POST"])
@admin_required
def admin_cancel(patient_id):
    ok, msg = s.cancel_booking(patient_id)
    flash(msg)
    return redirect(url_for("admin"))


@app.route("/admin/add-patient", methods=["POST"])
@admin_required
def admin_add_patient():
    name = request.form.get("name", "").strip()
    phone = clean_phone(request.form.get("phone"))
    age = request.form.get("age", "").strip()
    language = s.clean_language(request.form.get("language", "English"))

    if not name:
        flash("Please enter a name.")
    elif not phone:
        flash("Phone number looks wrong. Enter 10 digits.")
    elif age and not age.isdigit():
        flash("Age must be a number.")
    elif s.get_patient_by_phone(phone):
        flash("That phone number is already registered.")
    else:
        s.register_patient(name, phone, int(age) if age else None, language)
        flash(f"{name} added. They are waiting for a slot.")
    return redirect(url_for("admin"))


@app.route("/admin/schedule-calls", methods=["POST"])
@admin_required
def admin_schedule_calls():
    call_type = request.form.get("call_type", "booking")
    call_date = request.form.get("call_date", "")
    call_time = request.form.get("call_time", "")
    language = s.clean_language(request.form.get("language", "English"))
    lines = [ln.strip() for ln in request.form.get("people", "").splitlines() if ln.strip()]

    if call_type not in ("booking", "reminder"):
        flash("Pick a call type.")
        return redirect(url_for("admin"))
    if not lines:
        flash("Add at least one person.")
        return redirect(url_for("admin"))
    ok, msg = s.check_call_time(call_date, call_time)
    if not ok:
        flash(msg)
        return redirect(url_for("admin"))

    done, problems = 0, []
    for line in lines:
        name, _, raw_phone = line.replace("\t", ",").rpartition(",")
        name, phone = name.strip(), clean_phone(raw_phone)
        if not name or not phone:
            problems.append(f"Skipped '{line}': write it as  name, 10-digit phone")
            continue
        pid = s.register_patient(name, phone, None, language)
        ok, msg = s.schedule_call(pid, call_type, call_date, call_time)
        if ok:
            done += 1
        else:
            problems.append(f"{name} {msg}")

    flash(f"{done} call(s) scheduled for {call_date} at {call_time} (India time).")
    for problem in problems[:10]:
        flash(problem)
    return redirect(url_for("admin"))


@app.route("/admin/cancel-call/<int:call_id>", methods=["POST"])
@admin_required
def admin_cancel_call(call_id):
    ok, msg = s.cancel_scheduled_call(call_id)
    flash(msg)
    return redirect(url_for("admin"))


from demo_call import bp as demo_bp   # browser demo of the callbot
app.register_blueprint(demo_bp)

from twilio_call import bp as phone_bp
app.register_blueprint(phone_bp)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=os.getenv("FLASK_DEBUG") == "1") 