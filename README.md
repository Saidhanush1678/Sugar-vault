# Sugar Vault: 3D candy shop (Flask + SQLite)

## Run
```
pip install -r requirements.txt
python app.py
```
- Store: http://localhost:3000 (animated entry page, then the homepage)
- Admin: http://localhost:3000/admin

## Admin login
Username `Sravani`, password `Sravani@TSCS` (first run only).
Change the password in the admin page: **Password** in the left menu. After that the new password is
stored (hashed) in store.db. `ADMIN_USER` / `ADMIN_PASSWORD` only set the login when a new store.db is created.
If you forget the password, delete the `admin` row (or the whole store.db if you have no orders) and restart.

## Store
- 3D motion: floating 3D candies in the background, product cards that tilt with the mouse, pictures that fly into the cart, a candy burst after an order
- New: the shop refreshes itself every few seconds, so products you add (or stock changes) appear without reloading, with a 3D "New" badge
- New: a 3D candy ring orbits the entry page and the camera zooms into the store; a spinning 3D gift box appears after an order
- Product pictures, search, category chips, sorting
- Plus / minus quantity on every product card and in the cart (stops at the stock limit)
- "Add more chocolates and extras" suggestions in the cart (gift wrapping, greeting card, extra chocolate)
- Delivery details form and delivery estimate; cash on delivery. Free delivery over Rs 499, otherwise Rs 40
- Download the payment receipt (PDF) right after placing an order
- New: the checkout asks for an email. The customer gets an order confirmation with the receipt (PDF), and another email each time you change the status (Ordered, Shipped, Delivered with the paid receipt, Cancelled)

## Email setup (mail.env)
1. Open `mail.env`, paste your app password into `SMTP_PASSWORD` (Gmail: Google Account > Security > 2-step verification > App passwords). Sender and owner address are already `b21ec073@kitsw.ac.in`.
2. Restart the app, open the admin Dashboard and press **Send test email**.
3. Until a password is set, no mail leaves your computer: every email is saved as an `.eml` file in the `outbox/` folder so you can open and check it.
- You also get a "New order" email (with the receipt) at ADMIN_EMAIL for every order.
- A mail problem never blocks an order. If a send fails, the Dashboard shows the last error.

## Admin
- New: live updates. The admin page checks for changes every 4 seconds. A new order refreshes the lists by itself, plays a 2-second notification sound, flips in a green alert card and highlights the new row. The **Sound on/off** button is at the top. Browsers only allow sound after you click once on the page, so click anywhere after opening it. Keep the admin tab open (a tab hidden for a long time may be slowed by the browser).
- Dashboard: today's orders, active products, waiting to ship, low stock, latest orders
- Products: add / edit / hide / delete; upload a picture (PNG, JPG, GIF, WEBP, up to 3 MB) or use the default picture for the category
- Completed items: products that sold out (stock finished) with a Restock button, plus a total of delivered items
- Separate lists: Ordered, Shipped, Delivered, Cancelled and All orders; change status from the list
- Cancelling an order puts its items back in stock. Stock drops with each order; at 0 the product is deleted
  automatically (run with SOLD_OUT_ACTION=keep to keep it at stock 0 instead)
- Download receipts (PDF) per order
- Download Excel: orders and items separately, for the list you are viewing (e.g. only Shipped)
- Delete an order: it goes to the Recycle bin; Restore it or Delete forever (or Empty bin)
- Light / Dark theme button

## Before going live
- Change the admin password, use HTTPS, run with gunicorn (`gunicorn app:app`)
- Online payments (UPI/cards) are not included; add Razorpay or Stripe in create_order()

## Deploy on Render
1. Push this folder to a GitHub repo. `.gitignore` keeps `mail.env` (your password) out of Git.
2. In Render: **New > Blueprint**, pick the repo. It reads `render.yaml`.
3. Enter `ADMIN_PASSWORD` and `SMTP_PASSWORD` when asked (or later under Environment).
4. The database, uploaded pictures and saved emails live on the persistent disk at `/var/data` (`DATA_DIR`),
   so they survive redeploys. The first deploy copies the bundled `store.db` there.
5. Open your `https://sugar-vault-shop.onrender.com` URL; admin is at `/admin`.
- Render's free plan has no persistent disk, so use the `starter` plan (as in `render.yaml`), or the data resets on each deploy.
- Keep a single gunicorn worker (SQLite). Without `mail.env`, set the SMTP_* values in the Render dashboard instead.
