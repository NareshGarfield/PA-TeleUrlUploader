# Telegram Link Uploader Guide.

Send the bot a direct download link; it uploads the file (up to about 2 GB).
Run these in the VS Code PowerShell terminal inside this folder.

1. Create a NEW bot in @BotFather (do not reuse another bot's token).
2. `Copy-Item .env.example .env` then `code -r .env`. Fill API_ID, API_HASH,
   BOT_TOKEN. Leave OWNER_ID empty.
3. Change `my-tg-uploader` in fly.toml to a unique name.
4. Update your edited file (bot.py) to Oracle Server:

       $ip = "SERVER_IP"
       $key = "$HOME\.ssh\oracle.key"
       scp -i $key bot.py "ubuntu@${ip}:tg-uploader/"
       ssh -i $key ubuntu@$ip "grep -n 'def start_text' tg-uploader/bot.py"
       ssh -i $key -t ubuntu@$ip "sudo systemctl restart tguploader && sleep 5 && sudo systemctl --no-pager status tguploader && sudo journalctl -u tguploader -n 20 --no-pager"

6. Update your .env file to Oracle Server:

        $ip = "SERVER_IP"
        $key = "$HOME\.ssh\oracle.key"
        ssh -i $key ubuntu@$ip "cp -p tg-uploader/.env tg-uploader/.env.bak"
        scp -i $key .env "ubuntu@${ip}:tg-uploader/"
        ssh -i $key ubuntu@$ip "chmod 600 tg-uploader/.env"
        ssh -i $key -t ubuntu@$ip "sudo systemctl restart tguploader && sleep 5 && sudo journalctl -u tguploader -n 20 --no-pager"

7. Send a direct link. Rename with: `link | new name.ext`. Stop with /cancel.

Optional: add TARGET_CHAT=@yourchannel to .env to upload to a channel
(the bot must be an admin there), then import secrets again.

Only download files you have the right to copy and share.
