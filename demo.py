"""Run this to test the core logic: python demo.py"""
import os
import scheduler as s

if os.path.exists(s.DB_FILE):
    os.remove(s.DB_FILE)   # start fresh for the demo

s.init_db()
camp = s.create_camp("Village Health Camp", "Community Hall, Bengaluru",
                     "2026-12-20", "2026-12-21", capacity=2)
print("Camp created. Summary:", s.camp_summary(camp))

ravi = s.register_patient("Ravi", "+910000000001", 45)
sita = s.register_patient("Sita", "+910000000002", 60)
anu = s.register_patient("Anu", "+910000000003", 30)

slots = s.get_open_slots(camp, "2026-12-20")
first = slots[0]["id"]
print("Open slots on Dec 20:", len(slots))

print("Ravi books:", s.book_slot(ravi, first))
print("Sita books same slot:", s.book_slot(sita, first))
print("Anu books same slot (should be full):", s.book_slot(anu, first))
print("Ravi books again (should fail):", s.book_slot(ravi, slots[1]["id"]))
print("Ravi reschedules:", s.reschedule(ravi, slots[2]["id"]))
print("Ravi confirms:", s.confirm_booking(ravi))
print("Sita cancels:", s.cancel_booking(sita))
print("Anu books freed slot:", s.book_slot(anu, first))

s.log_call(ravi, "reminder", "confirmed", "Said he will come")
print("Bookings on Dec 20:")
for b in s.get_bookings_for_date("2026-12-20"):
    print("  ", b["name"], b["slot_time"], b["status"])
print("Final summary:", s.camp_summary(camp))