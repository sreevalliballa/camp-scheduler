"""
Test the callbot by typing. No phone, no Twilio.
  python chat_test.py booking
  python chat_test.py reminder
You play the patient. Type 'quit' to stop.
Needs GEMINI_API_KEY (or ANTHROPIC_API_KEY) in your .env file.
"""
import sys
from datetime import date, timedelta
import os

import scheduler as s
import callbot

s.DB_FILE = "chat_test.db"
if os.path.exists(s.DB_FILE):
    os.remove(s.DB_FILE)
s.init_db()

call_type = sys.argv[1] if len(sys.argv) > 1 else "booking"
start = date.today() + timedelta(days=1)
camp = s.create_camp("Test Health Camp", "Community Hall",
                     start.isoformat(), (start + timedelta(days=2)).isoformat(), capacity=2)
pid = s.register_patient("Ravi", "+910000000001", 45, "English")

if call_type == "reminder":
    first = s.get_open_slots(camp, start.isoformat())[2]
    s.book_slot(pid, first["id"])

session = callbot.CallSession(pid, call_type, camp)
print("BOT:", session.opening())
while not session.done:
    text = input("YOU: ").strip()
    if text.lower() == "quit":
        session.hang_up_early()
        break
    print("BOT:", session.handle_turn(text))

print("\nOutcome:", session.outcome)
print("Booking now:", s.get_active_booking(pid))