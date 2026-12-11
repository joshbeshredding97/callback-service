"""Callback service: missed-call text-back + callback request queue for local businesses.

Run:  ADMIN_PASSWORD=secret python app.py
Env:  ADMIN_PASSWORD, BASE_URL, TWILIO_SID, TWILIO_TOKEN, TWILIO_FROM (optional; without
      Twilio creds, SMS are logged to the sms_log table instead of sent)
"""
import base64
import os
import secrets
import sqlite3
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from functools import wraps
from html import escape

from flask import Flask, Response, abort, g, redirect, request

DB = os.environ.get("CALLBACK_DB", "callbacks.db")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme")
STATUSES = ["new", "contacted", "done", "no_answer"]

app = Flask(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS businesses(
  id INTEGER PRIMARY KEY, name TEXT, slug TEXT UNIQUE, owner_phone TEXT,
  twilio_number TEXT, sms_template TEXT, api_key TEXT);
CREATE TABLE IF NOT EXISTS callbacks(
  id INTEGER PRIMARY KEY, business_id INTEGER, name TEXT, phone TEXT, reason TEXT,
  preferred_time TEXT, status TEXT DEFAULT 'new', source TEXT, notes TEXT DEFAULT '',
  created_at TEXT);
CREATE TABLE IF NOT EXISTS sms_log(
  id INTEGER PRIMARY KEY, to_number TEXT, body TEXT, sent INTEGER, created_at TEXT);
"""
DEFAULT_TEMPLATE = ("Hi, sorry we missed your call at {name}! Reply with a good time "
                    "and we'll call you back, or request one here: {link}")


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(SCHEMA)
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def base_url():
    return os.environ.get("BASE_URL", request.host_url.rstrip("/"))


# ---------- SMS ----------
def send_sms(to, body, from_number=None):
    sid, token = os.environ.get("TWILIO_SID"), os.environ.get("TWILIO_TOKEN")
    sender = from_number or os.environ.get("TWILIO_FROM")
    sent = 0
    if sid and token and sender and to:
        try:
            data = urllib.parse.urlencode({"To": to, "From": sender, "Body": body}).encode()
            req = urllib.request.Request(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", data=data)
            auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
            req.add_header("Authorization", f"Basic {auth}")
            urllib.request.urlopen(req, timeout=10)
            sent = 1
        except Exception as e:  # noqa: BLE001
            app.logger.error("SMS failed: %s", e)
    db().execute("INSERT INTO sms_log(to_number,body,sent,created_at) VALUES(?,?,?,?)",
                 (to, body, sent, now()))
    db().commit()
    return bool(sent)


# ---------- auth ----------
def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        auth = request.authorization
        if not auth or not secrets.compare_digest(auth.password or "", ADMIN_PASSWORD):
            return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="admin"'})
        return f(*a, **k)
    return w


def biz_or_404(slug):
    b = db().execute("SELECT * FROM businesses WHERE slug=?", (slug,)).fetchone()
    if not b:
        abort(404)
    return b


def page(title, body):
    return f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>{escape(title)}</title><style>
body{{font:16px system-ui;max-width:720px;margin:24px auto;padding:0 16px;color:#1a1a1a}}
input,textarea,select,button{{font:inherit;padding:10px;margin:4px 0;width:100%;box-sizing:border-box;border:1px solid #bbb;border-radius:8px}}
button{{background:#111;color:#fff;border:0;cursor:pointer}} .card{{border:1px solid #ddd;border-radius:10px;padding:12px;margin:10px 0}}
.row{{display:flex;gap:6px}} .row form{{flex:1}} .tag{{font-size:12px;background:#eee;border-radius:6px;padding:2px 6px}}
small{{color:#666}}</style>{body}"""


# ---------- admin ----------
@app.get("/")
@admin_required
def admin_home():
    rows = db().execute("SELECT b.*, (SELECT COUNT(*) FROM callbacks c WHERE c.business_id=b.id AND c.status='new') n FROM businesses b").fetchall()
    items = "".join(
        f"<div class=card><b>{escape(r['name'])}</b> <span class=tag>{r['n']} new</span><br>"
        f"<small>Form: <a href='/b/{r['slug']}'>{base_url()}/b/{r['slug']}</a><br>"
        f"Dashboard: <a href='/d/{r['slug']}?key={r['api_key']}'>open</a><br>"
        f"Twilio voice status webhook: {base_url()}/twilio/voice/{r['slug']}<br>"
        f"Twilio SMS webhook: {base_url()}/twilio/sms/{r['slug']}</small></div>" for r in rows)
    return page("Admin", f"""<h2>Callback service</h2>{items or '<p>No businesses yet.</p>'}
<h3>Add business</h3><form method=post action=/admin/business>
<input name=name placeholder="Business name" required>
<input name=owner_phone placeholder="Owner phone for alerts (+1...)">
<input name=twilio_number placeholder="Twilio number (+1...)">
<textarea name=sms_template rows=3 placeholder="Missed-call text ({{name}}, {{link}} supported)"></textarea>
<button>Create</button></form>""")


@app.post("/admin/business")
@admin_required
def add_business():
    f = request.form
    slug = "".join(c if c.isalnum() else "-" for c in f["name"].lower()).strip("-")
    slug = f"{slug}-{secrets.token_hex(2)}"
    db().execute("INSERT INTO businesses(name,slug,owner_phone,twilio_number,sms_template,api_key) VALUES(?,?,?,?,?,?)",
                 (f["name"], slug, f.get("owner_phone", ""), f.get("twilio_number", ""),
                  f.get("sms_template") or DEFAULT_TEMPLATE, secrets.token_urlsafe(16)))
    db().commit()
    return redirect("/")


# ---------- public request form ----------
FORM = """<h2>Request a callback from {name}</h2>{msg}
<form method=post><input name=name placeholder="Your name" required>
<input name=phone type=tel placeholder="Phone number" required>
<input name=preferred_time placeholder="Best time to call (e.g. today after 3pm)">
<textarea name=reason rows=3 placeholder="What can we help with?"></textarea>
<input name=website style="display:none" tabindex=-1 autocomplete=off>
<label style="font-size:13px;display:block;margin:8px 0"><input type=checkbox name=consent required style="width:auto"> By submitting, I agree to receive a callback and related text messages from this business. Msg &amp; data rates may apply. Reply STOP to opt out, HELP for help. See <a href="/privacy">Privacy</a> and <a href="/terms">Terms</a>.</label>
<button>Call me back</button></form>"""


@app.route("/b/<slug>", methods=["GET", "POST"])
def request_form(slug):
    b = biz_or_404(slug)
    if request.method == "GET":
        return page(b["name"], FORM.format(name=escape(b["name"]), msg=""))
    f = request.form
    if f.get("website") or not f.get("consent"):  # honeypot / consent required
        return page(b["name"], "<p>Thanks!</p>")
    phone = f["phone"].strip()
    db().execute("INSERT INTO callbacks(business_id,name,phone,reason,preferred_time,source,created_at) VALUES(?,?,?,?,?,?,?)",
                 (b["id"], f["name"][:100], phone[:30], f.get("reason", "")[:1000],
                  f.get("preferred_time", "")[:100], "web", now()))
    db().commit()
    send_sms(phone, f"Thanks {f['name']}! {b['name']} got your request and will call you back soon.", b["twilio_number"])
    if b["owner_phone"]:
        send_sms(b["owner_phone"], f"New callback: {f['name']} {phone} - {f.get('reason','')[:80]}", b["twilio_number"])
    return page(b["name"], "<h2>Got it!</h2><p>We'll call you back soon.</p>")


# ---------- Twilio webhooks ----------
@app.post("/twilio/voice/<slug>")
def missed_call(slug):
    """Point the Twilio number's call *status callback* here."""
    b = biz_or_404(slug)
    if request.form.get("CallStatus") in ("no-answer", "busy", "failed"):
        caller = request.form.get("From", "")
        db().execute("INSERT INTO callbacks(business_id,name,phone,reason,source,created_at) VALUES(?,?,?,?,?,?)",
                     (b["id"], "Missed call", caller, "Missed call", "missed_call", now()))
        db().commit()
        body = (b["sms_template"] or DEFAULT_TEMPLATE).format(name=b["name"], link=f"{base_url()}/b/{b['slug']}")
        send_sms(caller, body, b["twilio_number"])
        if b["owner_phone"]:
            send_sms(b["owner_phone"], f"Missed call from {caller}. Auto text-back sent.", b["twilio_number"])
    return Response("<Response/>", mimetype="text/xml")


@app.post("/twilio/sms/<slug>")
def inbound_sms(slug):
    """Customer replies (e.g. 'call me at 3pm') get attached to their latest open callback."""
    b = biz_or_404(slug)
    caller, text = request.form.get("From", ""), request.form.get("Body", "")[:300]
    row = db().execute("SELECT id FROM callbacks WHERE business_id=? AND phone=? AND status='new' ORDER BY id DESC LIMIT 1",
                       (b["id"], caller)).fetchone()
    if row:
        db().execute("UPDATE callbacks SET preferred_time=? WHERE id=?", (text, row["id"]))
    else:
        db().execute("INSERT INTO callbacks(business_id,name,phone,reason,preferred_time,source,created_at) VALUES(?,?,?,?,?,?,?)",
                     (b["id"], "SMS reply", caller, "Inbound text", text, "sms", now()))
    db().commit()
    return Response("<Response><Message>Got it, we'll call you then!</Message></Response>", mimetype="text/xml")


# ---------- business dashboard ----------
def dash_auth(slug):
    b = biz_or_404(slug)
    if not secrets.compare_digest(request.values.get("key", ""), b["api_key"]):
        abort(403)
    return b


@app.get("/d/<slug>")
def dashboard(slug):
    b = dash_auth(slug)
    flt = request.args.get("status", "")
    q = "SELECT * FROM callbacks WHERE business_id=?" + (" AND status=?" if flt in STATUSES else "") + " ORDER BY id DESC"
    rows = db().execute(q, (b["id"], flt) if flt in STATUSES else (b["id"],)).fetchall()
    key = escape(b["api_key"])
    tabs = " ".join(f"<a href='?key={key}&status={s}'>{s}</a>" for s in STATUSES) + f" <a href='?key={key}'>all</a>"
    cards = ""
    for r in rows:
        btns = "".join(
            f"<form method=post action='/d/{slug}/{r['id']}'><input type=hidden name=key value='{key}'>"
            f"<input type=hidden name=status value={s}><button>{s}</button></form>" for s in STATUSES if s != r["status"])
        cards += (f"<div class=card><b>{escape(r['name'])}</b> <span class=tag>{r['status']}</span> "
                  f"<span class=tag>{r['source']}</span><br><a href='tel:{escape(r['phone'])}'>{escape(r['phone'])}</a>"
                  f"<br>{escape(r['reason'] or '')}<br><small>Best time: {escape(r['preferred_time'] or '-')} · {r['created_at']}</small>"
                  f"<div class=row>{btns}</div></div>")
    return page(b["name"], f"<h2>{escape(b['name'])} callbacks</h2><p>{tabs}</p>{cards or '<p>Nothing here.</p>'}")


@app.post("/d/<slug>/<int:cid>")
def set_status(slug, cid):
    b = dash_auth(slug)
    s = request.form.get("status")
    if s not in STATUSES:
        abort(400)
    db().execute("UPDATE callbacks SET status=? WHERE id=? AND business_id=?", (s, cid, b["id"]))
    db().commit()
    return redirect(f"/d/{slug}?key={b['api_key']}")


# ---------- public pages (needed for carrier registration) ----------
COMPANY = os.environ.get("COMPANY_NAME", "Callback Service")
CONTACT = os.environ.get("CONTACT_EMAIL", "contact@example.com")
FOOT = '<hr><small><a href="/site">Home</a> · <a href="/privacy">Privacy</a> · <a href="/terms">Terms</a></small>'


@app.get("/site")
def public_home():
    return page(COMPANY, f"""<h1>{escape(COMPANY)}</h1>
<p>Missed a call? We help local businesses recover missed calls. When a customer calls and nobody answers,
they get a text offering a callback, and the business sees every request in a simple queue.</p>
<h3>How it works</h3><ol><li>A customer calls and the call goes unanswered.</li>
<li>They receive one text asking for a good time to call back.</li>
<li>The business sees the request and calls them back.</li></ol>
<p>Business owners: contact <a href="mailto:{escape(CONTACT)}">{escape(CONTACT)}</a> for a free trial.</p>{FOOT}""")


@app.get("/privacy")
def privacy():
    return page("Privacy Policy", f"""<h1>Privacy Policy</h1><p>{escape(COMPANY)} provides missed-call text-back and callback request tools to local businesses.</p>
<h3>What we collect</h3><p>Phone number, name, message content and callback preferences that a person provides by calling a business that uses our service or by submitting a callback form.</p>
<h3>How we use it</h3><p>Only to send a callback-related text and to let that business return the call. We do not sell or share your SMS opt-in data or personal information with third parties for marketing purposes. We do not sell your information, and we do not share mobile numbers with third parties or affiliates for their marketing purposes.</p>
<h3>Service providers</h3><p>We use telecom and hosting providers (such as Twilio) to deliver messages and run the service.</p>
<h3>Opt out</h3><p>Reply STOP to any text to stop receiving messages. Reply HELP for help. Message frequency varies; message and data rates may apply.</p>
<h3>Contact</h3><p>{escape(CONTACT)}</p>{FOOT}""")


@app.get("/terms")
def terms():
    return page("Terms of Service", f"""<h1>Terms of Service</h1>
<p>{escape(COMPANY)} provides missed-call text-back and callback request tools. By requesting a callback you agree to receive a callback and related text messages from the business you contacted.</p>
<h3>SMS Terms</h3><p>By submitting the callback form or calling a business that uses {escape(COMPANY)}, you agree to receive a callback and related text messages about your request. Message frequency varies and is typically one to three messages per request. Message and data rates may apply. Reply STOP to opt out at any time and HELP for help. Consent is not a condition of any purchase. We do not sell or share your SMS opt-in data or personal information with third parties for marketing purposes.</p>
<p>The service is provided as is. Carriers are not liable for delayed or undelivered messages. Contact: {escape(CONTACT)}</p>{FOOT}""")


# ---------- outreach (cold text queue with approval + opt-out) ----------
OUTREACH_SCHEMA = """
CREATE TABLE IF NOT EXISTS leads(
  id INTEGER PRIMARY KEY, name TEXT, category TEXT, phone TEXT UNIQUE, contact TEXT,
  status TEXT DEFAULT 'draft', body TEXT, sent_at TEXT, reply TEXT);
CREATE TABLE IF NOT EXISTS optouts(phone TEXT PRIMARY KEY);
"""
PITCH = ("Hi, this is {me} in Manassas. When {name} misses a call, my system texts the caller "
         "back in seconds so the job doesn't go to the next company. Want a free 1-week trial? "
         "Reply STOP to opt out.")
SEND_LIMIT = int(os.environ.get("OUTREACH_DAILY_LIMIT", 20))


def odb():
    d = db()
    d.executescript(OUTREACH_SCHEMA)
    return d


@app.get("/admin/outreach")
@admin_required
def outreach_home():
    rows = odb().execute("SELECT * FROM leads ORDER BY id").fetchall()
    cards = "".join(
        f"<div class=card><b>{escape(r['name'])}</b> <span class=tag>{r['status']}</span><br>"
        f"<small>{escape(r['phone'])}</small><p>{escape(r['body'] or '')}</p>"
        f"{'<b>Reply:</b> ' + escape(r['reply']) if r['reply'] else ''}</div>" for r in rows)
    return page("Outreach", f"""<h2>Outreach queue</h2>
<form method=post action=/admin/outreach/approve><button>Approve all drafts</button></form>
<form method=post action=/admin/outreach/send><button>Send approved (max {SEND_LIMIT}/day)</button></form>{cards}""")


@app.post("/admin/outreach/approve")
@admin_required
def outreach_approve():
    odb().execute("UPDATE leads SET status='approved' WHERE status='draft'")
    db().commit()
    return redirect("/admin/outreach")


@app.post("/admin/outreach/send")
@admin_required
def outreach_send():
    d = odb()
    sent_today = d.execute("SELECT COUNT(*) FROM leads WHERE status='sent' AND sent_at LIKE ?",
                           (now()[:10] + "%",)).fetchone()[0]
    todo = d.execute("SELECT * FROM leads WHERE status='approved' LIMIT ?", (max(SEND_LIMIT - sent_today, 0),)).fetchall()
    for r in todo:
        if d.execute("SELECT 1 FROM optouts WHERE phone=?", (r["phone"],)).fetchone():
            d.execute("UPDATE leads SET status='optout' WHERE id=?", (r["id"],))
            continue
        ok = send_sms(r["phone"], r["body"])
        d.execute("UPDATE leads SET status=?, sent_at=? WHERE id=?", ("sent" if ok else "approved", now(), r["id"]))
    d.commit()
    return redirect("/admin/outreach")


@app.post("/twilio/outreach")
def outreach_inbound():
    """Point your outreach number's SMS webhook here. Handles STOP and logs replies."""
    d = odb()
    who, text = request.form.get("From", ""), request.form.get("Body", "")[:500]
    if text.strip().upper() in ("STOP", "UNSUBSCRIBE", "CANCEL", "QUIT", "END"):
        d.execute("INSERT OR IGNORE INTO optouts(phone) VALUES(?)", (who,))
        d.execute("UPDATE leads SET status='optout' WHERE phone=?", (who,))
        d.commit()
        return Response("<Response><Message>You're opted out.</Message></Response>", mimetype="text/xml")
    d.execute("UPDATE leads SET reply=?, status='replied' WHERE phone=?", (text, who))
    d.commit()
    return Response("<Response/>", mimetype="text/xml")


def load_leads(path, me):
    """CLI: python app.py load leads.csv 'Jon'  (columns: name,category,phone,contact)"""
    import csv
    with app.app_context():
        d = odb()
        for r in csv.DictReader(open(path)):
            d.execute("INSERT OR IGNORE INTO leads(name,category,phone,contact,body) VALUES(?,?,?,?,?)",
                      (r["name"], r["category"], r["phone"], r.get("contact", ""),
                       PITCH.format(me=me, name=r["name"])))
        d.commit()


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 4 and sys.argv[1] == "load":
        load_leads(sys.argv[2], sys.argv[3]); sys.exit()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
