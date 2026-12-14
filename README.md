# SpinChat

Random video and text chat (Chatroulette style) built with Python: Flask + Flask-SocketIO + WebRTC.
Video travels directly between the two browsers. The server only matches people and passes
connection details between them.

## What's included
**Matching**
- Random video or text-only chat (the two modes never mix)
- Interests: people who share an interest get matched first. After 6 seconds it falls back to anyone.
- Language filter ("only match my language") and a self-declared gender filter
- Nicknames and country flags, "You both like: ..." banner
- Next never re-matches you with the same person straight away

**During a chat**
- Mic and camera buttons, self-view, fullscreen
- Video effects (black & white, vintage, neon, alien, soft blur, pixelated). The other person sees them.
- Floating emoji reactions, "is typing..." indicator, sound effects, dark/light theme

**Accounts and friends**
- Sign up / log in (passwords hashed), optional Google login
- Friend request: one person asks, the other accepts. Friends list shows who is online.
- Invite an online friend into a direct chat

**Safety and moderation**
- Auto-blur: an AI model in the viewer's browser hides explicit video (Show anyway / Next)
- Report button with reason, optional screenshot and recent messages (with the reporter's consent)
- Admin panel at /admin: reports with evidence, ban/unban by IP or account, dismiss
- Automatic temporary ban when 3 different people report the same person within 24 hours
- Rate limits on messages, skipping, reports, logins and connections
- Report screenshots are deleted after 30 days

## Project layout
```
spinchat/
├── app.py            web pages, accounts, friends API, admin panel, Google login
├── realtime.py       live part: matching, WebRTC signaling, chat, reports, friends, invites
├── matching.py       the matching rules (pure Python, easy to change)
├── db.py             SQLite storage (accounts, friends, bans, reports)
├── config.py  utils.py  ratelimit.py  extensions.py
├── templates/        index.html (the app), admin.html
├── static/           style.css, app.js, data.js (country and language lists)
├── tests/test_backend.py
├── requirements.txt  Procfile  render.yaml  .env.example
└── data/             created automatically: database, secret key, report screenshots
```

## Run it on your computer (Windows)
```
cd spinchat
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python app.py
```
Open http://localhost:5000 in **two browser windows** and press Start in each.
If you only have one camera, use two different browsers (for example Chrome and Edge).

The admin panel is at http://localhost:5000/admin. The password is printed in the terminal when
the server starts and saved in `data/admin_password.txt` (or set your own with ADMIN_PASSWORD).

To try it from a phone on your Wi-Fi, the browser needs HTTPS for the camera:
```
pip install cryptography
set HTTPS=1
python app.py
```
then open `https://<your-pc-ip>:5000` and accept the certificate warning.

## Run the tests
```
python tests/test_backend.py
```

## Put it online
1. Push the folder to GitHub, then create a web service on Render (a `render.yaml` is included) or Railway
   (the `Procfile` is included). The start command is
   `gunicorn -w 1 --threads 100 -b 0.0.0.0:$PORT app:app`.
   Keep it to **one worker**: waiting lists and pairs live in memory.
2. Set the environment variables from `.env.example`: at least SECRET_KEY, ADMIN_PASSWORD,
   TRUST_PROXY=1 and COOKIE_SECURE=1.
3. Attach a persistent disk and point DATA_DIR at it. Without one, accounts, bans and reports are lost
   every time the service restarts or redeploys.
4. Add a TURN server (Metered, Twilio, or your own coturn) and set TURN_URL / TURN_USERNAME /
   TURN_CREDENTIAL. Without it, people on strict networks (offices, some mobile data) will connect
   to nobody.
5. Optional Google login: create an OAuth client in Google Cloud Console, register
   `https://YOUR-DOMAIN/auth/google/callback`, and set GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET.

## Things to know
- **Moderation is never "done".** Auto-blur is a helpful filter, not a guarantee, and it only protects the
  person watching. Check /admin regularly, and think carefully before opening a random video site to the public.
- IP bans also block everyone who shares that address (schools, offices, mobile networks). Prefer time limits.
- The gender filter is whatever people say about themselves. It is not verified.
- Effects are colour and pixel filters. Face-tracking effects (sunglasses, hats) need an extra library such as MediaPipe.
- When the tab is in the background, effects update slowly (browsers throttle timers).
- Auto-blur downloads about 6 MB the first time it runs, then it is cached by the browser.
- Flags come from flagcdn.com. If it can't be reached, the country code is shown instead.
