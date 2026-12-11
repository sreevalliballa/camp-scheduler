"""Real phone call layer (Twilio). Reuses callbot.CallSession and the demo helpers."""
import base64, hashlib, hmac, os
from functools import wraps
from xml.sax.saxutils import escape

import requests
from flask import Blueprint, Response, jsonify, redirect, request, url_for

import callbot
import scheduler as s
from demo_call import admin_only, _get_call, _latest_camp, SPEECH_LANGS, DONE_OUTCOMES

bp = Blueprint("phone_call", __name__)
PHONE = {}   # call_id -> {"session", "opening", "lang", "voice_lang", "misses"}

# Twilio voice names. Kannada/Telugu/Tamil names are my best guess: test them.
VOICES = {"English": "Google.en-IN-Standard-A", "Hindi": "Google.hi-IN-Standard-A",
          "Kannada": "Google.kn-IN-Standard-A", "Telugu": "Google.te-IN-Standard-A",
          "Tamil": "Google.ta-IN-Standard-A"}


def _base():
    return os.getenv("PUBLIC_BASE_URL", "").rstrip("/")


def _valid():
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    data = _base() + request.path + "".join(k + request.form[k] for k in sorted(request.form))
    mac = hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(mac).decode(),
                               request.headers.get("X-Twilio-Signature", ""))


def twilio_only(f):
    @wraps(f)
    def wrapper(*a, **k):
        if not _valid():
            return "Forbidden", 403
        return f(*a, **k)
    return wrapper


def _xml(body):
    return Response('<?xml version="1.0" encoding="UTF-8"?><Response>' + body + '</Response>',
                    mimetype="text/xml")


def _say(text, entry):
    voice = os.getenv("TWILIO_VOICE_" + entry["language"].upper(), VOICES.get(entry["language"], ""))
    v = f' voice="{voice}"' if voice else ""
    return f'<Say{v} language="{entry["speech"]}">{escape(text)}</Say>'


def _gather(call_id, text, entry):
    return (f'<Gather input="speech" language="{entry["speech"]}" speechTimeout="auto" timeout="6" '
            f'action="{_base()}/twilio/turn/{call_id}" method="POST">{_say(text, entry)}</Gather>')


def _close(call_id, sess):
    s.finish_scheduled_call(call_id, "done" if sess.outcome in DONE_OUTCOMES else "failed", sess.outcome)


def _e164(phone):
    p = "".join(ch for ch in (phone or "") if ch.isdigit() or ch == "+")
    if p.startswith("+"):
        return p
    p = p.lstrip("0")
    return "+91" + p if len(p) == 10 else "+" + p


@bp.route("/admin/phone-call/<int:call_id>/dial", methods=["POST"])
@admin_only
def dial(call_id):
    sid, tok, frm = (os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN"),
                     os.getenv("TWILIO_PHONE_NUMBER"))
    if not (sid and tok and frm and _base()):
        return "Missing TWILIO_* or PUBLIC_BASE_URL in .env", 400
    call = _get_call(call_id)
    if not call:
        return "Call not found", 404
    if call["status"] != "scheduled":
        return f"This call is already {call['status']}.", 400
    ready, why = callbot.brain_ready()
    if not ready:
        return why, 400
    camp = _latest_camp()
    if not camp:
        return "Create a camp first.", 400
    if call["call_type"] == "reminder" and not s.get_active_booking(call["patient_id"]):
        return "This person has no booking to remind about.", 400
    if not s.claim_call(call_id):
        return "Someone else just started this call.", 409
    try:
        sess = callbot.CallSession(call["patient_id"], call["call_type"], camp["id"])
        opening = sess.opening()
        lang = call["language"] or "English"
        PHONE[call_id] = {"session": sess, "opening": opening, "language": lang,
                          "speech": SPEECH_LANGS.get(lang, "en-IN"), "misses": 0}
        r = requests.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json", auth=(sid, tok),
            data={"To": _e164(call["phone"]), "From": frm,
                  "Url": f"{_base()}/twilio/voice/{call_id}",
                  "StatusCallback": f"{_base()}/twilio/status/{call_id}",
                  "StatusCallbackEvent": "completed"}, timeout=20)
        if r.status_code >= 300:
            raise RuntimeError(f"Twilio {r.status_code}: {r.text[:300]}")
    except Exception as e:
        PHONE.pop(call_id, None)
        s.finish_scheduled_call(call_id, "failed", "hung_up")
        return f"Could not place the call: {type(e).__name__}: {e}", 502
    return redirect(url_for("admin"))


@bp.route("/twilio/voice/<int:call_id>", methods=["POST"])
@twilio_only
def voice(call_id):
    e = PHONE.get(call_id)
    if not e:
        return _xml("<Hangup/>")
    return _xml(_gather(call_id, e["opening"], e) + "<Hangup/>")


@bp.route("/twilio/turn/<int:call_id>", methods=["POST"])
@twilio_only
def turn(call_id):
    e = PHONE.get(call_id)
    if not e:
        return _xml("<Hangup/>")
    text = (request.form.get("SpeechResult") or "").strip()
    if not text:
        e["misses"] += 1
        if e["misses"] >= 2:
            return _xml("<Hangup/>")     # status callback marks it failed
        return _xml(_gather(call_id, "Sorry, I could not hear you. Please say that again.", e) + "<Hangup/>")
    e["misses"] = 0
    sess = e["session"]
    try:
        reply = sess.handle_turn(text[:500])
    except Exception as ex:
        print(f"[phone] bot error: {type(ex).__name__}: {ex}")
        PHONE.pop(call_id, None)
        s.finish_scheduled_call(call_id, "failed", "hung_up")
        return _xml(_say("Sorry, there was a problem. Someone will call you back.", e) + "<Hangup/>")
    if sess.done:
        _close(call_id, sess)
        PHONE.pop(call_id, None)
        return _xml(_say(reply, e) + "<Hangup/>")
    return _xml(_gather(call_id, reply, e) + "<Hangup/>")


@bp.route("/twilio/status/<int:call_id>", methods=["POST"])
@twilio_only
def status(call_id):
    e = PHONE.pop(call_id, None)
    if e:   # call ended (no answer, busy, hung up) before the bot finished
        e["session"].hang_up_early("hung_up")
        s.finish_scheduled_call(call_id, "failed", "hung_up")
    return "", 204
