"""
Browser demo of the callbot (admin only).

Plays one SCHEDULED call inside the browser: the bot talks (ElevenLabs voice),
the staff member answers as the patient by voice or by typing.
The bot books / confirms / cancels in the REAL database, and the scheduled call
is marked done or failed, so you can show the whole flow without a phone number.

Needs in .env:
  GEMINI_API_KEY      - the bot's brain (or ANTHROPIC_API_KEY), see callbot.py
  ELEVENLABS_API_KEY  - the bot's voice (optional: without it the browser voice is used)
"""
import os
import secrets
from functools import wraps

import requests
from flask import (Blueprint, Response, jsonify, redirect, render_template,
                   request, session, url_for)

import callbot
import scheduler as s

bp = Blueprint("demo_call", __name__)

SESSIONS = {}            # token -> {"session": CallSession, "call_id": int}
MAX_SESSIONS = 50        # demo only: kept in memory, forgotten when the app restarts
DONE_OUTCOMES = {"booked", "rescheduled", "confirmed", "cancelled"}

# language on the patient record -> browser speech-recognition language
SPEECH_LANGS = {"English": "en-IN", "Hindi": "hi-IN", "Kannada": "kn-IN",
                "Telugu": "te-IN", "Tamil": "ta-IN"}
# Kannada and Telugu need ElevenLabs' newer v3 model; the others work with multilingual v2
V3_LANGUAGES = {"Kannada", "Telugu"}
DEFAULT_VOICE_ID = "JBFqnCBsd6RMkjVDRZzb"   # the example voice in ElevenLabs' docs


def admin_only(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            if request.method == "GET":
                return redirect(url_for("login"))
            return jsonify(error="Please log in again."), 401
        return f(*args, **kwargs)
    return wrapper


def _get_call(call_id):
    conn = s.get_conn()
    row = conn.execute("""
        SELECT c.id, c.patient_id, c.call_type, c.call_date, c.call_time, c.status,
               p.name, p.phone, p.language
        FROM scheduled_calls c JOIN patients p ON p.id = c.patient_id
        WHERE c.id = ?
    """, (call_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _latest_camp():
    conn = s.get_conn()
    row = conn.execute("SELECT * FROM camps ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return dict(row) if row else None


def _close(call_id, sess):
    """The conversation ended: record the result on the scheduled call."""
    status = "done" if sess.outcome in DONE_OUTCOMES else "failed"
    s.finish_scheduled_call(call_id, status, sess.outcome)


@bp.route("/admin/demo-call/<int:call_id>")
@admin_only
def page(call_id):
    call = _get_call(call_id)
    if not call:
        return "Call not found", 404
    language = call["language"] or "English"
    return render_template("demo_call.html", call=call,
                           speech_lang=SPEECH_LANGS.get(language, "en-IN"))


@bp.route("/admin/demo-call/<int:call_id>/start", methods=["POST"])
@admin_only
def start(call_id):
    call = _get_call(call_id)
    if not call:
        return jsonify(error="Call not found."), 404
    if call["status"] not in ("scheduled", "in_progress"):
        return jsonify(error=f"This call is already {call['status']}."), 400
    ready, why = callbot.brain_ready()
    if not ready:
        return jsonify(error=why), 400
    camp = _latest_camp()
    if not camp:
        return jsonify(error="Create a camp first so the bot has slots to offer."), 400
    if call["call_type"] == "reminder" and not s.get_active_booking(call["patient_id"]):
        return jsonify(error="This person has no booking to remind about."), 400
    if call["status"] == "scheduled" and not s.claim_call(call_id):
        return jsonify(error="Someone else just started this call."), 409

    try:
        sess = callbot.CallSession(call["patient_id"], call["call_type"], camp["id"])
        opening = sess.opening()
    except Exception as e:
        return jsonify(error=f"The bot could not start: {type(e).__name__}: {e}"), 502

    token = secrets.token_urlsafe(16)
    SESSIONS[token] = {"session": sess, "call_id": call_id}
    while len(SESSIONS) > MAX_SESSIONS:
        SESSIONS.pop(next(iter(SESSIONS)))
    return jsonify(token=token, reply=opening)


@bp.route("/admin/demo-call/<int:call_id>/turn", methods=["POST"])
@admin_only
def turn(call_id):
    data = request.get_json(silent=True) or {}
    token = data.get("token")
    entry = SESSIONS.get(token)
    text = (data.get("text") or "").strip()
    if not entry or entry["call_id"] != call_id:
        return jsonify(error="This call has expired. Please start the call again."), 400
    if not text:
        return jsonify(error="Say or type something first."), 400

    sess = entry["session"]
    try:
        reply = sess.handle_turn(text[:500])
    except Exception as e:
        return jsonify(error=f"The bot had a problem: {type(e).__name__}: {e}"), 502

    result = {"reply": reply, "done": sess.done}
    if sess.done:
        _close(call_id, sess)
        SESSIONS.pop(token, None)
        result["outcome"] = sess.outcome
    return jsonify(result)


@bp.route("/admin/demo-call/<int:call_id>/hangup", methods=["POST"])
@admin_only
def hangup(call_id):
    data = request.get_json(silent=True) or {}
    entry = SESSIONS.pop(data.get("token"), None)
    if entry and entry["call_id"] == call_id:
        entry["session"].hang_up_early("hung_up")
        s.finish_scheduled_call(call_id, "failed", "hung_up")
    return jsonify(ok=True)


@bp.route("/admin/tts", methods=["POST"])
@admin_only
def tts():
    """Turn the bot's sentence into audio with ElevenLabs. The key never leaves the server."""
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key:
        return jsonify(error="ELEVENLABS_API_KEY is missing in .env"), 501
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()[:600]
    language = data.get("language") or "English"
    if not text:
        return jsonify(error="No text to speak."), 400

    voice = os.getenv("ELEVENLABS_VOICE_ID", DEFAULT_VOICE_ID)
    model = os.getenv("ELEVENLABS_MODEL") or (
        "eleven_v3" if language in V3_LANGUAGES else "eleven_multilingual_v2")
    try:
        r = requests.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice}",
            params={"output_format": "mp3_44100_128"},
            headers={"xi-api-key": key, "Content-Type": "application/json"},
            json={"text": text, "model_id": model},
            timeout=25)
    except requests.RequestException:
        return jsonify(error="Could not reach ElevenLabs."), 502
    if r.status_code != 200:
        print(f"[tts] ElevenLabs returned {r.status_code} for model {model}: {r.text[:300]}")
        return jsonify(error=f"ElevenLabs returned {r.status_code}", model=model), 502
    return Response(r.content, mimetype="audio/mpeg")
