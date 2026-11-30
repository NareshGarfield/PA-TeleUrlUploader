# Telegram Link Uploader

Send the bot a direct download link; it uploads the file (up to about 2 GB).
Run these in the VS Code PowerShell terminal inside this folder.

1. Create a NEW bot in @BotFather (do not reuse another bot's token).
2. `Copy-Item .env.example .env` then `code -r .env`. Fill API_ID, API_HASH,
   BOT_TOKEN. Leave OWNER_ID empty.
3. Change `my-tg-uploader` in fly.toml to a unique name.
4. Deploy (use your app name):

       flyctl apps create my-tg-uploader
       Get-Content .env | flyctl secrets import
       flyctl deploy --ha=false

5. Send /start to the bot. Put the number it shows in OWNER_ID, save, then:

       Get-Content .env | flyctl secrets import
       flyctl status

6. Send a direct link. Rename with: `link | new name.ext`. Stop with /cancel.

Optional: add TARGET_CHAT=@yourchannel to .env to upload to a channel
(the bot must be an admin there), then import secrets again.

Logs: `flyctl logs`. Update: `flyctl deploy --ha=false`.

Only download files you have the right to copy and share.
