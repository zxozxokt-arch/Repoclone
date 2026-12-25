# Telegram publisher

Use only with content the source owner is allowed to share. Video watermarks are not altered.

```
config.py  models.py  sanitizer.py  router.py  media_probe.py
user_worker.py  bot_control.py  storage.py  main.py
.env.example  .gitignore  job.schema.json  requirements.txt  tests/
```

## Setup (Ubuntu VPS, Python 3.11+)
1. `sudo apt install ffmpeg python3-venv`, then install MEGAcmd from https://mega.io/cmd
2. `mega-login EMAIL PASSWORD` (once; the password is not stored in .env)
3. `python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt`
4. Session string (new account):
   `python -c "from telethon.sync import TelegramClient as C; from telethon.sessions import StringSession as S; c=C(S(),int(input('api_id: ')),input('api_hash: ')); c.start(); print(c.session.save())"`
5. `cp .env.example .env`, fill it in, `chmod 600 .env`
6. Join the source channel with the new account. Make it an admin of YOUR Main and Mega channels.
7. Add the bot as admin of the Main channel and send it /start.
8. Run: `python main.py`, or `pm2 start main.py --name tgpub --interpreter .venv/bin/python`

## Notes
- Only new source posts are picked up, not history or posts made while offline.
- Set RESOLVER_BOT only to a bot the source owner allows. Without it, use direct Mega links or `/link`.
- Photos sent as photos are compressed by Telegram; set PHOTOS_AS_FILE=true for originals.
- Transparent (alpha) videos are held as Pending.
- A crash between a send and its save can repost that one item.

## Tests
`python -m unittest discover -s tests`

## Upload to GitHub (Termux)
Create an empty **private** repository on github.com first.
```
pkg install git unzip
termux-setup-storage
cd ~ && unzip /sdcard/Download/tg_publisher_v2.zip && cd tg_publisher
git config --global user.name "YOUR_NAME"
git config --global user.email "YOUR_EMAIL"
git init -b main
git add .
git status        # .env and data/ must NOT be listed
git commit -m "Initial commit"
git remote add origin https://github.com/USERNAME/tg-publisher.git
git push -u origin main
```
When asked for a password, paste a fine-grained access token (Contents: read and write).
