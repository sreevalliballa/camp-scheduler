import os, re, json, sys
from datetime import timedelta
from unittest import mock
from xml.etree import ElementTree as ET
sys.path.insert(0, os.getcwd())
os.environ.update(SECRET_KEY="k", ADMIN_PASSWORD="pw", GEMINI_API_KEY="g", TWILIO_ACCOUNT_SID="ACtest",
                  TWILIO_AUTH_TOKEN="tok123", TWILIO_PHONE_NUMBER="+15550001111", PUBLIC_BASE_URL="https://demo-5000.app.github.dev")
import app, callbot, scheduler as s, twilio_call as tc
from twilio.request_validator import RequestValidator
import tempfile
s.DB_FILE = os.path.join(tempfile.mkdtemp(), 'test.db'); s.init_db()
P = F = 0
def check(label, ok):
    global P, F; print(("PASS " if ok else "FAIL ") + label); P += ok; F += (not ok)
def fake_llm(system, messages):
    last = messages[-1]["content"].lower()
    if last.startswith("(the call just connected") or last.startswith("(the call has started"):
        return json.dumps({"reply":"Hello, this is the health camp. When are you free?","action":"none","slot_id":None})
    ids = re.findall(r"id=(\d+):", system)
    if "book" in last and ids: return json.dumps({"reply":"Done, you are booked. Goodbye.","action":"book","slot_id":int(ids[0])})
    return json.dumps({"reply":"Which time suits you?","action":"none","slot_id":None})
callbot.llm = fake_llm
created = []; err = {"resp": None}
class R:
    def __init__(s, code, js): s.status_code, s._js, s.text = code, js, json.dumps(js)
    def json(s): return s._js
def fake_post(url, **kw):
    if err["resp"]: return err["resp"]
    created.append({"url": url, **kw}); return R(201, {"sid": "CA1"})
mock.patch.object(tc.requests, "post", side_effect=fake_post).start()
B = os.environ["PUBLIC_BASE_URL"]
def hook(c, path, params=None, signed=True):
    params = params or {}
    h = {"X-Twilio-Signature": RequestValidator("tok123").compute_signature(B + path, params)} if signed else {}
    return c.post(path, data=params, headers=h)
def xml(r): return ET.fromstring(r.get_data(as_text=True))
def st(i): r = [x for x in s.get_scheduled_calls() if x["id"] == i][0]; return (r["status"], r["outcome"])
def flashes(r): return re.findall(r'<div class="flash">(.*?)</div>', r.get_data(as_text=True))

s.get_conn().close()
tm = (s.now_ist() + timedelta(days=1)).strftime("%Y-%m-%d")
s.create_camp("Camp", "Hall", tm, tm)
pids = [s.register_patient(n, ph, 40, "English") for n, ph in
        [("Ravi","98450 12345"),("Anu","+919333333333"),("Dev","+919444444444"),("Eli","+919555555555"),("Bob","+919666666666")]]
for p in pids: s.schedule_call(p, "booking", tm, "10:00")
admin = app.app.test_client(); admin.post("/login", data={"username":"admin","password":"pw"}); anon = app.app.test_client()

check("anonymous cannot dial", anon.post("/admin/phone-call/1/dial").status_code in (302, 401) and not created)
err["resp"] = R(400, {"message": "The number +919845012345 is unverified. Trial accounts may only call verified numbers."})
r = admin.post("/admin/phone-call/1/dial", follow_redirects=True)
check("Twilio trial refusal shows Twilio's reason on the admin page", any("unverified" in f for f in flashes(r)))
check("refused call is back to 'scheduled' (retry possible)", st(1) == ("scheduled", None))
err["resp"] = None
r = admin.post("/admin/phone-call/1/dial", follow_redirects=True)
c = created[0]
check("dial places call: number formatted, webhooks correct", c["data"]["To"] == "+919845012345" and c["data"]["Url"] == B + "/twilio/voice/1" and c["data"]["StatusCallback"] == B + "/twilio/status/1")
check("call is in_progress; pressing again does not double-dial", st(1)[0] == "in_progress" and "already in_progress" in "".join(flashes(admin.post("/admin/phone-call/1/dial", follow_redirects=True))) and len(created) == 1)
check("unsigned / forged webhooks -> 403", hook(anon, "/twilio/voice/1", {"CallSid":"x"}, signed=False).status_code == 403 and anon.post("/twilio/voice/1", data={}, headers={"X-Twilio-Signature":"bad"}).status_code == 403)
root = xml(hook(anon, "/twilio/voice/1", {"CallSid":"x"})); g = root.find("Gather")
check("answer: Gather listens for speech in en-IN and reports silence", g.get("input") == "speech" and g.get("language") == "en-IN" and g.get("actionOnEmptyResult") == "true" and g.get("action") == B + "/twilio/turn/1")
check("answer: bot greeting is spoken", "health camp" in g.find("Say").text)
root = xml(hook(anon, "/twilio/turn/1", {"SpeechResult": "please book the first slot"}))
check("booking turn: goodbye + hangup", root.find("Hangup") is not None and root.find("Gather") is None and root.find("Say") is not None)
check("DB: call done/booked, patient booked", st(1) == ("done", "booked") and s.get_active_booking(pids[0]) is not None)
hook(anon, "/twilio/status/1", {"CallStatus":"completed"}); check("late status callback changes nothing", st(1) == ("done", "booked"))

admin.post("/admin/phone-call/2/dial"); hook(anon, "/twilio/voice/2")
root = xml(hook(anon, "/twilio/turn/2", {"SpeechResult": ""}))
check("1st silence: asks again, keeps listening", root.find("Gather") is not None)
root = xml(hook(anon, "/twilio/turn/2", {"SpeechResult": ""}))
check("2nd silence: hangs up", root.find("Gather") is None and root.find("Hangup") is not None)
hook(anon, "/twilio/status/2", {"CallStatus":"completed"})
check("silent call ends failed/hung_up", st(2) == ("failed", "hung_up"))

admin.post("/admin/phone-call/3/dial"); hook(anon, "/twilio/status/3", {"CallStatus":"no-answer"})
check("no-answer recorded as no_answer", st(3) == ("failed", "no_answer"))
admin.post("/admin/phone-call/4/dial"); hook(anon, "/twilio/status/4", {"CallStatus":"busy"})
check("busy recorded as busy", st(4) == ("failed", "busy"))
admin.post("/admin/phone-call/5/dial"); tc.PHONE.clear()      # simulate app restart mid-call
hook(anon, "/twilio/status/5", {"CallStatus":"completed"})
check("app restart mid-call: call not stuck in_progress", st(5) == ("failed", "app_restarted"))

for k in ("TWILIO_AUTH_TOKEN",):
    v = os.environ.pop(k); s.schedule_call(pids[0], "booking", tm, "11:00"); n = max(x["id"] for x in s.get_scheduled_calls())
    r = admin.post(f"/admin/phone-call/{n}/dial", follow_redirects=True)
    check("missing .env value -> clear message, call untouched", any("Missing in .env: TWILIO_AUTH_TOKEN" in f for f in flashes(r)) and st(n)[0] == "scheduled"); os.environ[k] = v
os.environ.pop("PUBLIC_BASE_URL"); os.environ["CODESPACE_NAME"] = "fuzzy-123"
check("Codespace public address worked out automatically", tc._base() == "https://fuzzy-123-5000.app.github.dev")
print(f"\n{P}/{P+F} passed")