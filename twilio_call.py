"""Real phone call layer (Twilio). Reuses callbot.CallSession and the demo helpers."""
import base64, hashlib, hmac, os
from functools import wraps
from xml.sax.saxutils import escape

import requests
from flask import Blueprint, Response, flash, jsonify, redirect, request, url_for

import callbot
import scheduler as s
from demo_call import admin_only, _get_call, _latest_camp, SPEECH_LANGS, DONE_OUTCOMES

bp = Blueprint("phone_call", __name__)
PHONE = {}   # call_id -> {"session", "opening", "lang", "voice_lang", "misses"}

# Twilio voice names, taken from Twilio's voice list.
# To use a different voice, set TWILIO_VOICE_ENGLISH / TWILIO_VOICE_TELUGU / TWILIO_VOICE_KANNADA in .env.
VOICES = {"English": "Google.en-IN-Standard-E", "Telugu": "Google.te-IN-Standard-C",
          "Kannada": "Google.kn-IN-Standard-A"}


def _base():
    url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    if not url and os.getenv("CODESPACE_NAME"):     # GitHub Codespaces: port 5000 must be set to Public
        domain = os.getenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
        url = f"https://{os.getenv('CODESPACE_NAME')}-5000.{domain}"
    return url


def _valid():
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    if not token:
        return False              # never trust a signature made with an empty key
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
    return (f'<Gather input="speech" language="{entry["speech"]}" speechTimeout="auto" timeout="6" actionOnEmptyResult="true" '
            f'action="{_base()}/twilio/turn/{call_id}" method="POST">{_say(text, entry)}</Gather>')


def _close(call_id, sess):
    s.finish_scheduled_call(call_id, "done" if sess.outcome in DONE_OUTCOMES else "failed", sess.outcome)


def _e164(phone):
    p = "".join(ch for ch in (phone or "") if ch.isdigit() or ch == "+")
    if p.startswith("+"):
        return p
    p = p.lstrip("0")
    return "+91" + p if len(p) == 10 else "+" + p


def _back(msg):
    flash(msg)
    return redirect(url_for("admin"))


@bp.route("/admin/phone-call/<int:call_id>/dial", methods=["POST"])
@admin_only
def dial(call_id):
    sid, tok, frm = (os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN"),
                     os.getenv("TWILIO_PHONE_NUMBER"))
    missing = [k for k, v in (("TWILIO_ACCOUNT_SID", sid), ("TWILIO_AUTH_TOKEN", tok),
                              ("TWILIO_PHONE_NUMBER", frm)) if not v]
    if missing:
        return _back("Missing in .env: " + ", ".join(missing))
    if not _base():
        return _back("No public address. In the Codespace Ports tab set port 5000 to Public, "
                     "or put PUBLIC_BASE_URL=https://... in .env.")
    call = _get_call(call_id)
    if not call:
        return _back("Call not found.")
    if call["status"] != "scheduled":
        return _back(f"This call is already {call['status']}.")
    ready, why = callbot.brain_ready()
    if not ready:
        return _back(why)
    camp = _latest_camp()
    if not camp:
        return _back("Create a camp first.")
    if call["call_type"] == "reminder" and not s.get_active_booking(call["patient_id"]):
        return _back("This person has no booking to remind about.")
    if not s.claim_call(call_id):
        return _back("Someone else just started this call.")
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
            try:
                reason = r.json().get("message", r.text[:300])
            except Exception:
                reason = r.text[:300]
            raise RuntimeError(f"Twilio refused: {reason}")
    except Exception as e:
        PHONE.pop(call_id, None)
        s.release_call(call_id)          # the phone never rang, so allow another try
        return _back(f"Could not place the call: {e}")
    return _back(f"Calling {call['name']}. Answer your phone, then refresh this page to see the result.")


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
        s.finish_scheduled_call(call_id, "failed", "bot_error")
        return _xml(_say("Sorry, there was a problem. Someone will call you back.", e) + "<Hangup/>")
    if sess.done:
        _close(call_id, sess)
        PHONE.pop(call_id, None)
        return _xml(_say(reply, e) + "<Hangup/>")
    return _xml(_gather(call_id, reply, e) + "<Hangup/>")


@bp.route("/twilio/status/<int:call_id>", methods=["POST"])
@twilio_only
def status(call_id):
    reason = {"no-answer": "no_answer", "busy": "busy", "failed": "call_failed",
              "canceled": "canceled"}.get(request.form.get("CallStatus", ""), "hung_up")
    e = PHONE.pop(call_id, None)
    if e:   # call ended (no answer, busy, hung up) before the bot finished
        e["session"].hang_up_early(reason)
        s.finish_scheduled_call(call_id, "failed", reason)
    else:   # bot already finished, or the app restarted mid-call and lost it
        call = _get_call(call_id)
        if call and call["status"] == "in_progress":
            s.finish_scheduled_call(call_id, "failed", "app_restarted")
    return "", 204