import hashlib
import hmac
import html as htmllib
import io
import json
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import textwrap
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from functools import wraps

from flask import Flask, Response, g, jsonify, request, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.path.dirname(os.path.abspath(__file__))


def load_env_file():
    """Read KEY=VALUE lines from mail.env (next to app.py) so no terminal setup is needed."""
    try:
        with open(os.path.join(BASE, "mail.env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip("\"'"))
    except OSError:
        pass


load_env_file()
# On Render, set DATA_DIR to the persistent disk mount (e.g. /var/data) so the database,
# uploaded pictures and saved emails survive redeploys. Locally it defaults to the project folder.
DATA_DIR = os.environ.get("DATA_DIR", "").strip()
if DATA_DIR:
    os.makedirs(DATA_DIR, exist_ok=True)
    DB_PATH = os.path.join(DATA_DIR, "store.db")
    UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
    # First deploy: start from the bundled store.db so existing products are kept
    _seed = os.path.join(BASE, "store.db")
    if not os.path.exists(DB_PATH) and os.path.exists(_seed):
        import shutil
        shutil.copyfile(_seed, DB_PATH)
else:
    DB_PATH = os.path.join(BASE, "store.db")
    UPLOAD_DIR = os.path.join(BASE, "public", "uploads")
IMG_DIR = os.path.join(BASE, "public", "img")
os.makedirs(UPLOAD_DIR, exist_ok=True)
TOKEN_TTL = 8 * 60 * 60
FREE_DELIVERY_OVER = 499
DELIVERY_FEE = 40
# "delete": a product is removed automatically when its stock reaches 0
# "keep":   it stays in the admin with stock 0 (hidden from the website)
SOLD_OUT_ACTION = os.environ.get("SOLD_OUT_ACTION", "delete")
STATUSES = ("new", "shipped", "delivered", "cancelled")
IST = timezone(timedelta(hours=5, minutes=30))

# First-run admin login: Sravani / Sravani@TSCS. After that the password lives (hashed) in the
# database and is changed from the admin page (ADMIN_USER / ADMIN_PASSWORD only seed a new database).
ADMIN_USER = os.environ.get("ADMIN_USER", "Sravani")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "Sravani@TSCS")

# Email (see mail.env). Without SMTP_PASSWORD no real mail is sent: copies are saved in the outbox/ folder.
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "b21ec073@kitsw.ac.in")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "").replace(" ", "")  # app passwords are shown with spaces
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "b21ec073@kitsw.ac.in")
MAIL_FROM_NAME = os.environ.get("MAIL_FROM_NAME", "Sugar Vault")
MAIL_ON = bool(SMTP_PASSWORD)
OUTBOX = os.path.join(DATA_DIR or BASE, "outbox")
MAIL_LAST = {"ok": None, "when": "", "error": ""}

app = Flask(__name__, static_folder="public", static_url_path="")


@app.route("/uploads/<path:name>")
def uploaded_file(name):
    return send_from_directory(UPLOAD_DIR, name)
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024
MAX_IMAGE = 3 * 1024 * 1024

SEED = [
    ("70% dark chocolate bar", "100 g, snap-style", 249, "🍫", "Chocolates", 40),
    ("Hazelnut milk chocolate", "100 g, creamy", 279, "🌰", "Chocolates", 25),
    ("Salted caramel truffles", "Box of 12", 399, "🍯", "Chocolates", 15),
    ("Fruit gumball jar", "250 g, mixed flavors", 199, "🍬", "Candies", 30),
    ("Sour worms", "150 g pouch", 129, "🐛", "Candies", 50),
    ("Mint toffee pouch", "200 g, wrapped", 179, "🧿", "Toffees", 20),
    ("Butterscotch toffees", "200 g, wrapped", 159, "🟡", "Toffees", 4),
    ("Strawberry swirl lollipops", "Pack of 6", 149, "🍭", "Lollipops", 35),
    ("Rainbow mega lollipop", "One 120 g pop", 99, "🌈", "Lollipops", 3),
    ("Mixed box of 24", "Bars, toffees and gums", 899, "🎁", "Gift boxes", 12),
]
EXTRAS = [
    ("Gift wrapping", "Ribbon and wrap for your order", 30, "🎀", "Extras", 200),
    ("Greeting card", "Handwritten card, add your message in the address note", 20, "💌", "Extras", 200),
    ("Extra chocolate bar", "Small 40 g milk chocolate", 59, "🍫", "Extras", 100),
]


# ---------- database ----------
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, isolation_level=None, timeout=10)  # autocommit
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            n TEXT NOT NULL, d TEXT NOT NULL DEFAULT '',
            p INTEGER NOT NULL CHECK (p >= 0),
            e TEXT NOT NULL DEFAULT '🍬',
            cat TEXT NOT NULL DEFAULT 'Candies',
            stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0),
            visible INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            name TEXT NOT NULL, phone TEXT NOT NULL, address TEXT NOT NULL,
            city TEXT NOT NULL, state TEXT NOT NULL, pincode TEXT NOT NULL,
            subtotal INTEGER NOT NULL, fee INTEGER NOT NULL, total INTEGER NOT NULL,
            payment TEXT NOT NULL DEFAULT 'COD',
            status TEXT NOT NULL DEFAULT 'new',
            lines TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sold_out (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            n TEXT NOT NULL, d TEXT NOT NULL DEFAULT '', p INTEGER NOT NULL,
            cat TEXT NOT NULL, img TEXT NOT NULL DEFAULT '', sold_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS admin (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            username TEXT NOT NULL, pw_hash TEXT NOT NULL
        );
        """
    )
    # older databases: add the new columns
    pcols = [r[1] for r in conn.execute("PRAGMA table_info(products)")]
    if "img" not in pcols:
        conn.execute("ALTER TABLE products ADD COLUMN img TEXT NOT NULL DEFAULT ''")
    ocols = [r[1] for r in conn.execute("PRAGMA table_info(orders)")]
    if "deleted_at" not in ocols:
        conn.execute("ALTER TABLE orders ADD COLUMN deleted_at TEXT")
    if "email" not in ocols:
        conn.execute("ALTER TABLE orders ADD COLUMN email TEXT NOT NULL DEFAULT ''")
    if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
        conn.executemany("INSERT INTO products (n, d, p, e, cat, stock) VALUES (?,?,?,?,?,?)", SEED)
    if conn.execute("SELECT COUNT(*) FROM products WHERE cat = 'Extras'").fetchone()[0] == 0:
        conn.executemany("INSERT INTO products (n, d, p, e, cat, stock) VALUES (?,?,?,?,?,?)", EXTRAS)
    if conn.execute("SELECT COUNT(*) FROM admin").fetchone()[0] == 0:
        conn.execute("INSERT INTO admin (id, username, pw_hash) VALUES (1, ?, ?)",
                     (ADMIN_USER, generate_password_hash(ADMIN_PASSWORD)))
    conn.commit()
    conn.close()


def default_image(cat):
    slug = re.sub(r"[^a-z0-9]+", "-", cat.lower()).strip("-")
    if slug and os.path.exists(os.path.join(IMG_DIR, slug + ".svg")):
        return f"/img/{slug}.svg"
    return "/img/default.svg"


IMG_URL = re.compile(r"/uploads/[0-9a-f]{32}\.(png|jpg|gif|webp)")


def drop_image(url):
    if url and IMG_URL.fullmatch(url):
        try:
            os.remove(os.path.join(UPLOAD_DIR, os.path.basename(url)))
        except OSError:
            pass


def product_dict(r, admin=False):
    out = {"id": r["id"], "n": r["n"], "d": r["d"], "p": r["p"], "img": r["img"] or default_image(r["cat"]),
           "cat": r["cat"], "stock": r["stock"]}
    if admin:
        out["custom"] = bool(r["img"])
    if admin:
        out["visible"] = bool(r["visible"])
    return out


# ---------- auth ----------
tokens = {}


def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if tokens.get(token, 0) < time.time():
            return jsonify(error="Not logged in"), 401
        return fn(*a, **kw)
    return wrapper


@app.post("/api/admin/login")
def login():
    body = request.get_json(silent=True) or {}
    user = str(body.get("username", "")).strip()
    supplied = str(body.get("password", ""))
    row = db().execute("SELECT * FROM admin WHERE id = 1").fetchone()
    ok = row is not None and row["username"].lower() == user.lower() \
        and check_password_hash(row["pw_hash"], supplied)
    if not ok:
        time.sleep(0.6)
        return jsonify(error="Wrong username or password"), 401
    token = secrets.token_hex(24)
    tokens[token] = time.time() + TOKEN_TTL
    return jsonify(token=token, username=row["username"])


@app.post("/api/admin/password")
@admin_required
def change_password():
    body = request.get_json(silent=True) or {}
    current, new = str(body.get("current", "")), str(body.get("new", ""))
    row = db().execute("SELECT * FROM admin WHERE id = 1").fetchone()
    if not check_password_hash(row["pw_hash"], current):
        time.sleep(0.6)
        return jsonify(error="Current password is wrong"), 400
    if len(new) < 8 or len(new) > 100:
        return jsonify(error="New password must be 8 to 100 characters"), 400
    if new == current:
        return jsonify(error="New password must be different"), 400
    db().execute("UPDATE admin SET pw_hash = ? WHERE id = 1", (generate_password_hash(new),))
    mine = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    for t in [t for t in tokens if t != mine]:  # log out every other session
        del tokens[t]
    return jsonify(ok=True)


# ---------- public API ----------
@app.get("/")
def home():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/admin")
@app.get("/admin/")
def admin_page():
    return send_from_directory(app.static_folder, "admin.html")


@app.get("/favicon.ico")
def favicon():
    return "", 204


@app.get("/api/config")
def config():
    return jsonify(freeOver=FREE_DELIVERY_OVER, fee=DELIVERY_FEE)


@app.get("/api/products")
def public_products():
    rows = db().execute("SELECT * FROM products WHERE visible = 1 AND stock > 0 ORDER BY id").fetchall()
    return jsonify([product_dict(r) for r in rows])


class OrderError(Exception):
    pass


def check_customer(c):
    rules = {
        "name": r".{2,80}", "phone": r"[6-9]\d{9}", "pincode": r"\d{6}",
        "city": r".{2,60}", "state": r".{2,60}", "address": r".{5,200}",
        "email": r"[^@\s]{1,64}@[^@\s]{1,100}\.[^@\s.]{2,}",
    }
    out = {}
    for key, pattern in rules.items():
        val = str(c.get(key, "")).strip()
        if not re.fullmatch(pattern, val, re.S):
            raise OrderError(f"Please check the {key} field.")
        out[key] = val
    return out


@app.post("/api/orders")
def create_order():
    body = request.get_json(silent=True) or {}
    try:
        cust = check_customer(body.get("customer") or {})
        if body.get("payment", "COD") != "COD":
            raise OrderError("Only cash on delivery is available right now.")
        want = {}
        for it in body.get("items") or []:
            try:
                pid, qty = int(it["id"]), int(it["qty"])
            except (KeyError, TypeError, ValueError):
                raise OrderError("Invalid cart.")
            if not 1 <= qty <= 50:
                raise OrderError("Invalid quantity.")
            want[pid] = want.get(pid, 0) + qty
        if not want:
            raise OrderError("Your cart is empty.")
    except OrderError as e:
        return jsonify(error=str(e)), 400

    conn = db()
    conn.execute("BEGIN IMMEDIATE")  # lock so two buyers can't take the last item
    try:
        lines, subtotal = [], 0
        for pid, qty in want.items():
            r = conn.execute("SELECT * FROM products WHERE id = ? AND visible = 1", (pid,)).fetchone()
            if r is None or r["stock"] <= 0:
                raise OrderError("An item in your cart just sold out.")
            if r["stock"] < qty:
                raise OrderError(f"Only {r['stock']} of {r['n']} left.")
            left = r["stock"] - qty
            if left == 0 and SOLD_OUT_ACTION == "delete":
                conn.execute("INSERT INTO sold_out (n,d,p,cat,img,sold_at) VALUES (?,?,?,?,?,?)",
                             (r["n"], r["d"], r["p"], r["cat"], r["img"], datetime.now(IST).isoformat()))
                conn.execute("DELETE FROM products WHERE id = ?", (pid,))
            else:
                conn.execute("UPDATE products SET stock = ? WHERE id = ?", (left, pid))
            lines.append({"id": pid, "name": r["n"], "qty": qty, "price": r["p"]})
            subtotal += r["p"] * qty  # price always comes from the database
        fee = 0 if subtotal >= FREE_DELIVERY_OVER else DELIVERY_FEE
        total = subtotal + fee
        now = datetime.now(IST)
        cur = conn.execute(
            "INSERT INTO orders (created_at,name,phone,address,city,state,pincode,subtotal,fee,total,lines,email)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (now.isoformat(), cust["name"], cust["phone"], cust["address"], cust["city"],
             cust["state"], cust["pincode"], subtotal, fee, total, json.dumps(lines), cust["email"]),
        )
        conn.execute("COMMIT")
    except OrderError as e:
        conn.execute("ROLLBACK")
        return jsonify(error=str(e)), 409
    except Exception:
        conn.execute("ROLLBACK")
        raise
    fmt = lambda d: d.strftime("%a, %d %b")
    eta = f"{fmt(now + timedelta(days=3))} – {fmt(now + timedelta(days=5))}"
    placed = conn.execute("SELECT * FROM orders WHERE id = ?", (cur.lastrowid,)).fetchone()
    send_order_mail(dict(placed), "placed")  # confirmation + receipt to the customer, alert to the owner
    return jsonify(id=cur.lastrowid, subtotal=subtotal, fee=fee, total=total, eta=eta, email=cust["email"])


# ---------- admin API ----------
def clean(body):
    out = {}
    for key, limit in (("n", 80), ("d", 120), ("e", 8), ("cat", 40)):
        if isinstance(body.get(key), str) and body[key].strip():
            out[key] = body[key].strip()[:limit]
    if isinstance(body.get("d"), str):
        out["d"] = body["d"].strip()[:120]
    for key, top in (("p", 10_000_000), ("stock", 1_000_000)):
        try:
            if body.get(key) is not None and 0 <= float(body[key]) <= top:
                out[key] = int(round(float(body[key])))
        except (TypeError, ValueError):
            pass
    if isinstance(body.get("visible"), bool):
        out["visible"] = int(body["visible"])
    if isinstance(body.get("img"), str) and (body["img"] == "" or IMG_URL.fullmatch(body["img"])):
        out["img"] = body["img"]  # "" goes back to the default picture
    return out


@app.get("/api/admin/products")
@admin_required
def admin_products():
    rows = db().execute("SELECT * FROM products ORDER BY id").fetchall()
    return jsonify([product_dict(r, admin=True) for r in rows])


@app.post("/api/admin/products")
@admin_required
def add_product():
    d = clean(request.get_json(silent=True) or {})
    if not d.get("n") or "p" not in d:
        return jsonify(error="Name and price are required"), 400
    cur = db().execute(
        "INSERT INTO products (n,d,p,e,cat,stock,visible,img) VALUES (?,?,?,?,?,?,?,?)",
        (d["n"], d.get("d", ""), d["p"], d.get("e", "🍬"), d.get("cat", "Candies"),
         d.get("stock", 0), d.get("visible", 1), d.get("img", "")),
    )
    r = db().execute("SELECT * FROM products WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(product_dict(r, admin=True)), 201


@app.put("/api/admin/products/<int:pid>")
@admin_required
def update_product(pid):
    d = clean(request.get_json(silent=True) or {})
    if not d:
        return jsonify(error="Nothing to update"), 400
    old = db().execute("SELECT img FROM products WHERE id = ?", (pid,)).fetchone()
    sets = ", ".join(f"{k} = ?" for k in d)  # keys come from clean(), never from the request
    cur = db().execute(f"UPDATE products SET {sets} WHERE id = ?", (*d.values(), pid))
    if cur.rowcount == 0:
        return jsonify(error="Not found"), 404
    if "img" in d and old and old["img"] != d["img"]:
        drop_image(old["img"])
    r = db().execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
    return jsonify(product_dict(r, admin=True))


@app.patch("/api/admin/products/<int:pid>/visibility")
@admin_required
def set_visibility(pid):
    r = db().execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
    if r is None:
        return jsonify(error="Not found"), 404
    body = request.get_json(silent=True) or {}
    vis = body["visible"] if isinstance(body.get("visible"), bool) else not r["visible"]
    db().execute("UPDATE products SET visible = ? WHERE id = ?", (int(vis), pid))
    r = db().execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
    return jsonify(product_dict(r, admin=True))


@app.delete("/api/admin/products/<int:pid>")
@admin_required
def delete_product(pid):
    old = db().execute("SELECT img FROM products WHERE id = ?", (pid,)).fetchone()
    if db().execute("DELETE FROM products WHERE id = ?", (pid,)).rowcount == 0:
        return jsonify(error="Not found"), 404
    drop_image(old["img"])
    return jsonify(ok=True)


@app.get("/api/admin/soldout")
@admin_required
def soldout_list():
    rows = db().execute("SELECT * FROM sold_out ORDER BY id DESC").fetchall()
    return jsonify([{"id": r["id"], "n": r["n"], "d": r["d"], "p": r["p"], "cat": r["cat"],
                     "img": r["img"] or default_image(r["cat"]), "soldAt": r["sold_at"]} for r in rows])


@app.post("/api/admin/soldout/<int:sid>/restock")
@admin_required
def soldout_restock(sid):
    try:
        stock = int((request.get_json(silent=True) or {}).get("stock"))
    except (TypeError, ValueError):
        stock = 0
    if not 1 <= stock <= 1_000_000:
        return jsonify(error="Enter how many are in stock now (1 or more)"), 400
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    r = conn.execute("SELECT * FROM sold_out WHERE id = ?", (sid,)).fetchone()
    if r is None:
        conn.execute("ROLLBACK")
        return jsonify(error="Not found"), 404
    conn.execute("INSERT INTO products (n,d,p,cat,stock,img) VALUES (?,?,?,?,?,?)",
                 (r["n"], r["d"], r["p"], r["cat"], stock, r["img"]))
    conn.execute("DELETE FROM sold_out WHERE id = ?", (sid,))
    conn.execute("COMMIT")
    return jsonify(ok=True)


@app.delete("/api/admin/soldout/<int:sid>")
@admin_required
def soldout_remove(sid):
    r = db().execute("SELECT img FROM sold_out WHERE id = ?", (sid,)).fetchone()
    if r is None:
        return jsonify(error="Not found"), 404
    db().execute("DELETE FROM sold_out WHERE id = ?", (sid,))
    drop_image(r["img"])
    return jsonify(ok=True)


MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"))


@app.post("/api/admin/upload")
@admin_required
def upload_image():
    f = request.files.get("file")
    if f is None:
        return jsonify(error="Choose a picture first"), 400
    data = f.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        return jsonify(error="Picture is too big (limit 3 MB)"), 400
    ext = next((e for m, e in MAGIC if data.startswith(m)), None)
    if ext is None and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = "webp"
    if ext is None:
        return jsonify(error="Use a PNG, JPG, GIF or WEBP picture"), 400
    name = f"{secrets.token_hex(16)}.{ext}"
    with open(os.path.join(UPLOAD_DIR, name), "wb") as out:
        out.write(data)
    return jsonify(url=f"/uploads/{name}")


def order_dict(r):
    keys = ("id", "name", "phone", "email", "address", "city", "state", "pincode",
            "subtotal", "fee", "total", "payment", "status")
    out = {k: r[k] for k in keys}
    out["createdAt"] = r["created_at"]
    out["deletedAt"] = r["deleted_at"]
    out["lines"] = json.loads(r["lines"])
    return out


@app.get("/api/admin/orders")
@admin_required
def admin_orders():
    bin_ = request.args.get("bin") == "1"
    cond = "NOT NULL" if bin_ else "NULL"
    rows = db().execute(f"SELECT * FROM orders WHERE deleted_at IS {cond} ORDER BY id DESC").fetchall()
    return jsonify([order_dict(r) for r in rows])


@app.patch("/api/admin/orders/<int:oid>")
@admin_required
def update_order(oid):
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in STATUSES:
        return jsonify(error="Invalid status"), 400
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    r = conn.execute("SELECT * FROM orders WHERE id = ? AND deleted_at IS NULL", (oid,)).fetchone()
    if r is None:
        conn.execute("ROLLBACK")
        return jsonify(error="Not found"), 404
    if r["status"] == "cancelled" and status != "cancelled":
        conn.execute("ROLLBACK")
        return jsonify(error="Cancelled orders can't be reopened"), 409
    if status == "cancelled" and r["status"] != "cancelled":
        for line in json.loads(r["lines"]):  # put the items back in stock (skips deleted products)
            conn.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (line["qty"], line["id"]))
    conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, oid))
    conn.execute("COMMIT")
    if status != r["status"]:  # tell the customer (the delivered mail carries the paid receipt)
        send_order_mail(dict(conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()), status)
    return jsonify(ok=True)


# ---------- recycle bin for orders ----------
@app.delete("/api/admin/orders/<int:oid>")
@admin_required
def trash_order(oid):
    cur = db().execute("UPDATE orders SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
                       (datetime.now(IST).isoformat(), oid))
    if cur.rowcount == 0:
        return jsonify(error="Not found"), 404
    return jsonify(ok=True)


@app.post("/api/admin/orders/<int:oid>/restore")
@admin_required
def restore_order(oid):
    cur = db().execute("UPDATE orders SET deleted_at = NULL WHERE id = ? AND deleted_at IS NOT NULL", (oid,))
    if cur.rowcount == 0:
        return jsonify(error="Not found in the bin"), 404
    return jsonify(ok=True)


@app.delete("/api/admin/orders/<int:oid>/permanent")
@admin_required
def purge_order(oid):
    cur = db().execute("DELETE FROM orders WHERE id = ? AND deleted_at IS NOT NULL", (oid,))
    if cur.rowcount == 0:
        return jsonify(error="Only orders in the bin can be deleted forever"), 404
    return jsonify(ok=True)


@app.post("/api/admin/bin/empty")
@admin_required
def empty_bin():
    n = db().execute("DELETE FROM orders WHERE deleted_at IS NOT NULL").rowcount
    return jsonify(deleted=n)


# ---------- payment receipts (PDF) ----------
def latin(text):
    return str(text).encode("latin-1", "replace").decode("latin-1")


def make_receipt(o):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4
    green = (0.18, 0.55, 0.34)
    c.setFillColorRGB(*green)
    c.rect(0, h - 90, w, 90, stroke=0, fill=1)
    c.setFillColorRGB(1, 1, 1)
    c.setFont("Helvetica-Bold", 26)
    c.drawString(40, h - 52, "Sugar Vault")
    c.setFont("Helvetica", 11)
    c.drawString(40, h - 72, "Payment receipt")
    c.setFont("Helvetica-Bold", 13)
    c.drawRightString(w - 40, h - 52, f"Order #{o['id']}")
    c.setFont("Helvetica", 11)
    placed = datetime.fromisoformat(o["created_at"]).strftime("%d %b %Y, %I:%M %p")
    c.drawRightString(w - 40, h - 72, placed)

    c.setFillColorRGB(0.1, 0.1, 0.1)
    y = h - 125
    c.setFont("Helvetica-Bold", 11)
    c.drawString(40, y, "Billed and delivered to")
    c.setFont("Helvetica", 11)
    y -= 16
    for line in [o["name"], "Phone: " + o["phone"]] + textwrap.wrap(
            f"{o['address']}, {o['city']}, {o['state']} - {o['pincode']}", 80):
        c.drawString(40, y, latin(line))
        y -= 15

    paid = o["status"] == "delivered"
    cancelled = o["status"] == "cancelled"
    label = "CANCELLED" if cancelled else ("PAID (cash received)" if paid else "PAYMENT DUE ON DELIVERY (cash)")
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(w - 40, h - 125, "Payment method: Cash on delivery")
    c.setFillColorRGB(*(0.7, 0.1, 0.1) if cancelled else green)
    c.drawRightString(w - 40, h - 141, label)
    c.setFillColorRGB(0.1, 0.1, 0.1)

    y -= 14

    def header(y):
        c.setFillColorRGB(*green)
        c.roundRect(40, y - 6, w - 80, 22, 6, stroke=0, fill=1)
        c.setFillColorRGB(1, 1, 1)
        c.setFont("Helvetica-Bold", 10.5)
        c.drawString(50, y, "Item")
        c.drawRightString(330, y, "Qty")
        c.drawRightString(430, y, "Price")
        c.drawRightString(w - 50, y, "Amount")
        c.setFillColorRGB(0.1, 0.1, 0.1)
        return y - 26

    y = header(y)
    c.setFont("Helvetica", 10.5)
    for ln in json.loads(o["lines"]):
        if y < 120:
            c.showPage()
            y = header(h - 60)
            c.setFont("Helvetica", 10.5)
        c.drawString(50, y, latin(ln["name"])[:55])
        c.drawRightString(330, y, str(ln["qty"]))
        c.drawRightString(430, y, f"Rs. {ln['price']}")
        c.drawRightString(w - 50, y, f"Rs. {ln['price'] * ln['qty']}")
        y -= 18
    c.line(40, y + 8, w - 40, y + 8)
    y -= 10
    for name, val in (("Subtotal", f"Rs. {o['subtotal']}"),
                      ("Delivery", f"Rs. {o['fee']}" if o["fee"] else "FREE")):
        c.setFont("Helvetica", 11)
        c.drawRightString(430, y, name)
        c.drawRightString(w - 50, y, val)
        y -= 17
    c.setFont("Helvetica-Bold", 13)
    c.drawRightString(430, y - 2, "Total")
    c.drawRightString(w - 50, y - 2, f"Rs. {o['total']}")
    c.setFont("Helvetica-Oblique", 9.5)
    c.setFillColorRGB(0.4, 0.4, 0.4)
    c.drawCentredString(w / 2, 50, "Thank you for shopping at Sugar Vault. This is a computer-generated receipt.")
    c.save()
    return buf.getvalue()


def receipt_response(r):
    return Response(make_receipt(r), mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="receipt-{r["id"]}.pdf"', "Cache-Control": "no-store"})


@app.get("/api/orders/<int:oid>/receipt")
def public_receipt(oid):
    r = db().execute("SELECT * FROM orders WHERE id = ? AND deleted_at IS NULL", (oid,)).fetchone()
    phone = request.args.get("phone", "")
    if r is None or not hmac.compare_digest(phone.encode(), r["phone"].encode()):
        return jsonify(error="Receipt not found"), 404
    return receipt_response(r)


@app.get("/api/admin/orders/<int:oid>/receipt")
@admin_required
def admin_receipt(oid):
    r = db().execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
    if r is None:
        return jsonify(error="Not found"), 404
    return receipt_response(r)


# ---------- live updates for the admin page ----------
@app.get("/api/admin/pulse")
@admin_required
def pulse():
    """Tiny fingerprint of orders / products. The admin page polls it and reloads only when it changes."""
    c = db()
    parts = [tuple(r) for r in c.execute("SELECT id, status, deleted_at FROM orders ORDER BY id")]
    parts += [tuple(r) for r in c.execute("SELECT id, n, p, stock, visible, img FROM products ORDER BY id")]
    parts += [tuple(r) for r in c.execute("SELECT id FROM sold_out ORDER BY id")]
    last = c.execute("SELECT COALESCE(MAX(id), 0) FROM orders").fetchone()[0]
    return jsonify(sig=hashlib.md5(repr(parts).encode()).hexdigest(), lastId=last)


# ---------- email to customers ----------
STATUS_TEXT = {
    "new": ("Your order is being prepared", "We have received your order and are getting it ready."),
    "shipped": ("Your order has been shipped", "Good news, your order is on its way. Please keep the cash ready for delivery."),
    "delivered": ("Your order was delivered", "Your order has been delivered. Thank you for shopping with us! Your paid receipt is attached."),
    "cancelled": ("Your order was cancelled", "Your order has been cancelled and the items went back to stock. You have not been charged."),
}
STATUS_COLOR = {"new": "#e0a63a", "shipped": "#3a86e0", "delivered": "#2e8b57", "cancelled": "#c2413b"}


def _layout(title, intro, o, badge=None, extra=""):
    esc = htmllib.escape
    lines = json.loads(o["lines"])
    rows = "".join(
        f'<tr><td style="padding:7px 0;border-bottom:1px solid #f0d5c8">{esc(l["name"])}</td>'
        f'<td style="padding:7px 8px;border-bottom:1px solid #f0d5c8;text-align:center">{l["qty"]}</td>'
        f'<td style="padding:7px 0;border-bottom:1px solid #f0d5c8;text-align:right">₹{l["price"] * l["qty"]}</td></tr>'
        for l in lines)
    chip = (f'<span style="display:inline-block;background:{badge[1]};color:#fff;border-radius:999px;'
            f'padding:3px 14px;font-weight:700;font-size:13px">{esc(badge[0])}</span>') if badge else ""
    fee = f"₹{o['fee']}" if o["fee"] else "FREE"
    return (
        '<div style="background:#fff4ec;padding:24px 12px;font-family:Arial,Helvetica,sans-serif;color:#3b1a14">'
        '<table role="presentation" width="100%" style="max-width:560px;margin:0 auto;background:#fff;border-radius:16px;overflow:hidden">'
        '<tr><td style="background:#2e8b57;color:#fff;padding:20px 24px"><div style="font-size:24px;font-weight:700">Sugar Vault</div>'
        f'<div style="opacity:.9">Order #{o["id"]}</div></td></tr>'
        f'<tr><td style="padding:24px"><h2 style="margin:0 0 8px;font-size:21px">{esc(title)}</h2>{chip}'
        f'<p style="line-height:1.55">{intro}</p>{extra}'
        '<table role="presentation" width="100%" style="border-collapse:collapse;font-size:14px;margin-top:8px">'
        '<tr style="color:#7a4a3f;text-align:left"><th style="padding:6px 0">Item</th><th style="padding:6px 8px">Qty</th>'
        f'<th style="padding:6px 0;text-align:right">Amount</th></tr>{rows}'
        f'<tr><td colspan="2" style="padding:8px 0;text-align:right">Delivery</td><td style="text-align:right">{fee}</td></tr>'
        f'<tr><td colspan="2" style="padding:6px 0;text-align:right;font-weight:700">Total</td>'
        f'<td style="text-align:right;font-weight:700">₹{o["total"]}</td></tr></table>'
        f'<p style="font-size:13px;color:#7a4a3f;margin-top:18px">Delivering to: {esc(o["name"])}, {esc(o["address"])}, '
        f'{esc(o["city"])}, {esc(o["state"])} - {esc(o["pincode"])}. Payment: cash on delivery.</p>'
        '</td></tr></table></div>')


def _plain(head, intro, o):
    lines = "\n".join(f"  {l['qty']} x {l['name']}  -  Rs. {l['price'] * l['qty']}" for l in json.loads(o["lines"]))
    return (f"{head}\n\n{intro}\n\nOrder #{o['id']}\n{lines}\n  Delivery: Rs. {o['fee']}\n  Total: Rs. {o['total']}\n\n"
            f"Deliver to: {o['name']}, {o['address']}, {o['city']}, {o['state']} - {o['pincode']}\n\n- Sugar Vault")


def customer_mail(o, kind):
    esc = htmllib.escape
    if kind == "placed":
        placed = datetime.fromisoformat(o["created_at"])
        f = lambda d: d.strftime("%a, %d %b")
        eta = f"{f(placed + timedelta(days=3))} – {f(placed + timedelta(days=5))}"
        head = "Thank you for your order!"
        intro = (f"Hi {o['name']}, we have received your order. Please pay ₹{o['total']} in cash when it arrives. "
                 f"Estimated delivery: {eta}. Your payment receipt is attached.")
        badge, subject = ("Order placed", "#e2336b"), f"Order #{o['id']} received – Sugar Vault"
    else:
        head, msg = STATUS_TEXT[kind]
        intro = f"Hi {o['name']}, {msg[0].lower() + msg[1:]}"
        badge, subject = (kind.capitalize() if kind != "new" else "Preparing", STATUS_COLOR[kind]), f"{head} – Order #{o['id']}"
    return subject, _plain(head, intro, o), _layout(head, esc(intro), o, badge)


def admin_mail(o):
    esc = htmllib.escape
    head = f"New order #{o['id']} – ₹{o['total']}"
    intro = f"{o['name']} · {o['phone']} · {o['email'] or 'no email'}"
    extra = (f'<p style="background:#fff4ec;border-radius:10px;padding:10px 14px;font-size:14px">'
             f'{esc(o["address"])}, {esc(o["city"])}, {esc(o["state"])} - {esc(o["pincode"])}</p>')
    return head, _plain(head, intro, o), _layout(head, esc(intro), o, ("New order", "#e2336b"), extra)


def build_mail(to, subject, text, html_body, pdf=None, pdf_name="receipt.pdf"):
    m = EmailMessage()
    m["Subject"] = subject
    m["From"] = formataddr((MAIL_FROM_NAME, SMTP_USER or "shop@localhost"))
    m["To"] = to
    m.set_content(text)
    m.add_alternative(html_body, subtype="html")
    if pdf:
        m.add_attachment(pdf, maintype="application", subtype="pdf", filename=pdf_name)
    return m


def deliver(msg):
    """Send by SMTP, or save an .eml copy in outbox/ when SMTP is not set up. Never raises."""
    try:
        if MAIL_ON:
            ctx = ssl.create_default_context()
            if SMTP_PORT == 465:
                with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20, context=ctx) as s:
                    s.login(SMTP_USER, SMTP_PASSWORD)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
                    s.starttls(context=ctx)
                    s.login(SMTP_USER, SMTP_PASSWORD)
                    s.send_message(msg)
        else:
            os.makedirs(OUTBOX, exist_ok=True)
            name = f"{datetime.now(IST):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}.eml"
            with open(os.path.join(OUTBOX, name), "wb") as f:
                f.write(bytes(msg))
        MAIL_LAST.update(ok=True, when=datetime.now(IST).isoformat(), error="")
        return True
    except Exception as e:  # a mail problem must never break an order
        MAIL_LAST.update(ok=False, when=datetime.now(IST).isoformat(), error=f"{type(e).__name__}: {e}"[:300])
        print("[mail] failed:", MAIL_LAST["error"])
        return False


def send_order_mail(o, kind):
    """o is a plain dict of the order row. Runs in the background so the shop never waits for email."""
    def work():
        pdf = None
        if kind in ("placed", "delivered"):
            try:
                pdf = make_receipt(o)
            except Exception as e:
                print("[mail] receipt failed:", e)
        name = f"receipt-{o['id']}.pdf"
        if o.get("email"):
            subject, text, body = customer_mail(o, kind)
            deliver(build_mail(o["email"], subject, text, body, pdf, name))
        if kind == "placed" and ADMIN_EMAIL:
            subject, text, body = admin_mail(o)
            deliver(build_mail(ADMIN_EMAIL, subject, text, body, pdf, name))
    threading.Thread(target=work, daemon=True).start()


@app.get("/api/admin/mail")
@admin_required
def mail_status():
    return jsonify(configured=MAIL_ON, to=ADMIN_EMAIL, sender=SMTP_USER, last=MAIL_LAST)


@app.post("/api/admin/mail/test")
@admin_required
def mail_test():
    if not ADMIN_EMAIL:
        return jsonify(error="ADMIN_EMAIL is empty in mail.env"), 400
    ok = deliver(build_mail(ADMIN_EMAIL, "Sugar Vault test email", "Email from Sugar Vault is working.",
                            "<p style='font-family:Arial'>Email from <b>Sugar Vault</b> is working. 🍬</p>"))
    if not ok:
        return jsonify(error=MAIL_LAST["error"] or "Could not send the email"), 502
    return jsonify(ok=True, saved=not MAIL_ON, to=ADMIN_EMAIL)


# ---------- Excel downloads ----------
def safe_cell(v):
    # stop customer-typed text from running as a formula when opened in Excel
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def xlsx_response(title, headers, rows, filename):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(headers)
    for row in rows:
        ws.append([safe_cell(v) for v in row])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2E8B57")
        cell.alignment = Alignment(vertical="center")
    ws.freeze_panes = "A2"
    for i, col in enumerate(ws.columns, 1):
        width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
        ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(width + 3, 10), 50)
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


def export_rows():
    status = request.args.get("status", "all")
    if status != "all" and status not in STATUSES:
        status = "all"
    q = "SELECT * FROM orders WHERE deleted_at IS NULL" + ("" if status == "all" else " AND status = ?")
    rows = db().execute(q + " ORDER BY id", () if status == "all" else (status,)).fetchall()
    return status, rows


def when(r):
    return datetime.fromisoformat(r["created_at"]).strftime("%Y-%m-%d %H:%M")


@app.get("/api/admin/export/orders.xlsx")
@admin_required
def export_orders():
    status, rows = export_rows()
    data = []
    for r in rows:
        lines = json.loads(r["lines"])
        data.append([r["id"], when(r), r["status"], r["name"], r["phone"], r["address"], r["city"],
                     r["state"], r["pincode"], sum(l["qty"] for l in lines),
                     ", ".join(f"{l['qty']} x {l['name']}" for l in lines),
                     r["subtotal"], r["fee"], r["total"], r["payment"]])
    return xlsx_response("Orders", ["Order ID", "Date", "Status", "Customer", "Phone", "Address", "City", "State",
                                    "Pincode", "Total qty", "Items", "Subtotal (Rs)", "Delivery (Rs)",
                                    "Total (Rs)", "Payment"], data,
                         f"orders-{status}-{datetime.now(IST):%Y%m%d}.xlsx")


@app.get("/api/admin/export/items.xlsx")
@admin_required
def export_items():
    status, rows = export_rows()
    data = []
    for r in rows:
        for l in json.loads(r["lines"]):
            data.append([r["id"], when(r), r["status"], r["name"], r["phone"], l["name"], l["qty"],
                         l["price"], l["price"] * l["qty"]])
    return xlsx_response("Items", ["Order ID", "Date", "Status", "Customer", "Phone", "Product", "Qty",
                                   "Unit price (Rs)", "Line total (Rs)"], data,
                         f"items-{status}-{datetime.now(IST):%Y%m%d}.xlsx")


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 3000))
    print(f"Store: http://localhost:{port}   Admin: http://localhost:{port}/admin")
    print("Email:", f"sending from {SMTP_USER}" if MAIL_ON else "not set up yet (copies are saved in the outbox folder, see mail.env)")
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=port)
