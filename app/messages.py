"""All user-facing text in one place, so it's easy to translate (e.g. to Roman Urdu)."""
from datetime import timedelta

from app.budget import CycleStatus, Tip
from app.tariff import crossing_penalty


def _d(x) -> str:
    return x.strftime("%d %b")


WELCOME = (
    "Assalam o Alaikum{name}! 👋 I'm *Bijli Budget*.\n\n"
    "I help you keep your K-Electric units under control so your bill doesn't jump.\n\n"
    "To start, send me a clear *photo of your latest KE bill* (the whole bill, flat on a table, good light). 📸\n\n"
    "_Privacy: I don't keep your bill photo or your name. I keep your units, usage history and the "
    "last 4 digits of your account number, and your number is stored encrypted. The photo is read by "
    "an AI service (Google Gemini). Reply STOP to pause messages, or DELETE to erase everything._"
)

ASK_BILL_AGAIN = "Please send a *photo* (or screenshot) of your KE bill to continue. 📸"
PDF_NOT_SUPPORTED = "I can't read PDF files yet. Please send a *screenshot* or photo of the bill instead."
READING_BILL = "Got it, reading your bill… ⏳"
OCR_FAILED = ("I couldn't read that bill clearly. 😕 Please try again with the whole bill in frame, "
              "flat, in good light, and not blurry.")
NOT_A_BILL = "That doesn't look like a KE electricity bill. Please send a photo of your KE bill."
BAD_IMAGE = ("I couldn't open that file. 😕 Please send the bill as a normal *photo* "
             "(JPG/PNG, under 10 MB).")
TOO_MANY_BILLS = "You've sent a lot of bill photos today. Please try again tomorrow. 🙏"
SERVICE_BUSY = "Bill reading is paused for a while because of high demand. Please try again later. 🙏"

CONFIRM_DELETE = ("⚠️ This permanently deletes *everything* I have about you: your bills, usage history, "
                  "check-ins and settings. It can't be undone.\n\nDelete all your data?")
DELETED = ("✅ All your data has been deleted. If you message me again, I'll start fresh as a new user.")
DELETE_CANCELLED = "OK, nothing was deleted. 👍"
NOTHING_TO_DELETE = "I don't have any data about you, so there's nothing to delete. ✅"


def bill_summary(ocr: dict) -> str:
    lines = ["✅ *Bill read successfully*"]
    if ocr.get("units_billed") is not None:
        lines.append(f"• Units this bill: *{ocr['units_billed']}*")
    if ocr.get("reading_date_present"):
        lines.append(f"• Meter read on: {_d(ocr['reading_date_present'])}")
    if ocr.get("protected") is True:
        lines.append("• Category: *Protected* 🛡️")
    elif ocr.get("protected") is False:
        lines.append("• Category: *Non-protected*")
    hist = ocr.get("history") or []
    if hist:
        units = [h["units"] for h in hist]
        lines.append(f"• History: {len(hist)} months (avg {round(sum(units) / len(units))}, max {max(units)})")
    if ocr.get("warnings"):
        lines.append("\n_Some parts were unclear, so my first estimates may be rough. They improve with every bill._")
    lines.append("\nNow 5 quick questions about your home 🏠")
    return "\n".join(lines)


Q_AC_COUNT = "1/5 — How many *ACs* do you have?"
Q_AC_TYPE = "2/5 — Are your ACs *inverter* or *non-inverter*? (Check the sticker or remote if unsure.)"
Q_AC_TON = "3/5 — What size is your main AC?"
Q_FRIDGE = "4/5 — How many *fridges/freezers*?"
Q_MOTOR = "5/5 — Do you run an *electric water motor*?"
Q_HEATER = "Last one — do you use an *electric heater or electric geyser*?"


def plan_message(st: CycleStatus, projected: float, protected: bool | None, tips: list[Tip]) -> str:
    lines = ["📊 *Your plan for this billing month*",
             f"Cycle: {_d(st.cycle_start)} → {_d(st.cycle_end - timedelta(days=1))}",
             f"Expected if nothing changes: *~{round(projected)} units*",
             f"Your limit: *{st.threshold} units* (I aim for {st.target} to be safe)"]
    if protected and st.threshold == 200:
        p = crossing_penalty()
        lines.append(f"\n⚠️ Going even 1 unit over 200 can cost ~Rs {p['one_month_jump']:,} more this month, "
                     f"and you lose protected rates for {p['months_to_regain']} months.")
    lines.append(f"\n🎯 To stay under the limit you can use up to *{st.daily_allowance} units/day*.")
    if st.ac_hours_allowed is not None:
        lines.append(f"❄️ That's about *{st.ac_hours_allowed} hrs of AC* a day.")
    if st.heater_hours_allowed is not None:
        lines.append(f"🔥 Or about *{st.heater_hours_allowed} hrs of electric heater* a day.")
    if tips:
        lines.append("\n💡 *Best ways to save for your home:*")
        for t in tips:
            lines.append(f"• {t.text} (~{round(t.units_per_month)} units/month)")
    lines.append("\nEvery evening I'll ask a 1-tap question about your usage so I can keep this accurate. "
                 "Type *status* anytime, or *help* for commands.")
    return "\n".join(lines)


def morning_message(st: CycleStatus) -> str:
    icon = {"safe": "🟢", "tight": "🟡", "over": "🔴"}[st.status]
    lines = [f"{icon} *Day {st.day_number} of your billing month* ({st.days_left} days left)",
             f"Used so far: ~{round(st.units_so_far)} units",
             f"On track for: *~{round(st.projected_total)}* / {st.threshold}"]
    if st.status == "safe":
        lines.append("You're on track. 👍")
    elif st.status == "tight":
        lines.append("You're close to your limit — small cuts today help.")
    else:
        lines.append(f"⚠️ At this pace you'll cross *{st.threshold}*. Let's bring it down.")
    if "allowance_below_base" in st.notes:
        lines.append("Even with no AC you may cross the limit — skip the iron/heater/washing machine where you can.")
    else:
        lines.append(f"\n🎯 Today's budget: up to *{st.daily_allowance} units*")
        if st.ac_hours_allowed is not None:
            lines.append(f"❄️ AC: up to *{st.ac_hours_allowed} hrs* today")
        if st.heater_hours_allowed is not None:
            lines.append(f"🔥 Electric heater: up to *{st.heater_hours_allowed} hrs* today")
    if st.checkin_coverage < 0.5 and st.day_number > 3:
        lines.append("\n_Tip: answer the evening question so these numbers stay accurate._")
    if st.stale_bill:
        lines.append("\n🧾 Your new bill should be out — send me a photo so I can recalibrate.")
    return "\n".join(lines)


CHECKIN_AC = "🌙 Quick check-in: how long did the AC run *today*?"
CHECKIN_HEATER = "🌙 Quick check-in: how long did the electric heater/geyser run *today*?"
CHECKIN_GENERAL = "🌙 Quick check-in: compared to a normal day, how was your electricity use *today*?"


def checkin_thanks(est: float, st: CycleStatus) -> str:
    return (f"Noted ✅ ~{round(est, 1)} units today. On track for ~{round(st.projected_total)}/{st.threshold}. "
            f"Tomorrow's budget: {st.daily_allowance} units.")


def new_bill_message(actual: int | None, predicted: float | None) -> str:
    if actual is not None and predicted:
        err = abs(predicted - actual) / actual * 100 if actual else 0
        return (f"🧾 New bill saved: *{actual} units*. I predicted ~{round(predicted)} "
                f"({round(err)}% off). I've recalibrated for your home. 🔧")
    return "🧾 New bill saved and your plan is updated. 🔧"


HELP = ("*Commands*\n"
        "• *status* — where you stand today\n"
        "• *plan* — this month's plan + saving tips\n"
        "• *checkin* — log today's usage\n"
        "• send a *bill photo* — update with your new bill\n"
        "• *reset* — redo the setup questions\n"
        "• *stop* / *start* — pause or resume daily messages\n"
        "• *delete* — permanently erase all your data")
STOPPED = "Paused. You won't get daily messages. Reply *start* anytime to resume."
STARTED = "Welcome back! Daily messages are on again. ✅"
UNKNOWN = "Sorry, I didn't get that. Type *help* to see what I can do."
