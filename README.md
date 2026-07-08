# LAN Drop

LAN Drop turns any folder on your computer into a live, browsable, downloadable file share for everyone on the same local network — no uploading, no zipping, no copying files around. The host machine runs a single Python script, and files are streamed straight from disk to whoever requests them.

## Features

- **Zero-copy sharing** — files are read directly from their original location and streamed on demand, nothing is duplicated.
- **Browsable folders** — visitors can navigate shared folders just like a file explorer, not just download a flat list.
- **Folder download as ZIP** — download an entire shared folder (or subfolder) as a single `.zip`, generated on the fly.
- **Built-in chat** — a simple live chat room for everyone connected to the share, with drag-and-drop file sharing straight from chat.
- **Peer uploads** — any connected user can share a file from their own machine by uploading/dropping it, without needing host access.
- **Optional password protection** — lock the room with a password set at launch or changed live by the host.
- **Host-only disk browsing** — only the computer running the script can browse its whole disk to add more shares; everyone else is sandboxed to what's been shared.
- **Pure standard library** — no dependencies, runs anywhere with Python 3.7+.

## Requirements

- Python 3.7 or later
- No external packages — uses only the Python standard library (`http.server`, `threading`, `socket`, `zipfile`, `json`, `uuid`)

## Usage

Run the script on the computer that has the files you want to share:

```bash
# Share a single folder
python3 lan_share_last.py ./carla

# Share multiple folders or files at once
python3 lan_share_last.py ./a ./b

# Require a password to enter the room
python3 lan_share_last.py ./carla --password lab3

# Use a custom port (default is 8000)
python3 lan_share_last.py ./carla --port 9000
```

After launch, the script prints a link such as `http://<your-ip>:8000` — share this with other devices on the same network.

### On the client side

1. Open the link in a browser.
2. Enter a display name (and the password, if one was set).
3. Browse the shared folders and download any file or folder (as a ZIP).
4. Chat with everyone else connected, and optionally drag-and-drop your own files into the chat to share them.

## How It Works

The script starts a `ThreadingHTTPServer` and serves a self-contained single-page web app (HTML/CSS/JS embedded in the Python file) alongside a small JSON API:

| Endpoint | Purpose |
|---|---|
| `/api/join` | Join the shared room with a name (and password if set) |
| `/api/poll` | Long-poll for new chat/share/user events |
| `/api/ls` | List contents of a shared folder |
| `/api/get` | Download a single file |
| `/api/zip` | Stream a folder as a ZIP archive |
| `/api/browse` | Host-only: browse the local disk to pick new shares |
| `/api/share` | Host-only: register a new folder/file share |
| `/api/upload` | Any joined user can upload a file to share with the room |
| `/api/chat` | Send a chat message |
| `/api/setpassword` | Host-only: set or clear the room password |
| `/api/unshare` | Remove a share (host, or the user who added it) |

All paths are resolved and checked against the shared base directory to prevent path traversal outside of what has been explicitly shared.

## Security Notes

- LAN Drop is designed for **trusted local networks** (home, lab, classroom), not the public internet.
- Only the host computer can browse the full local disk; connected clients only see the folders explicitly shared with them.
- Setting a password restricts who can join the room, but traffic is unencrypted HTTP — avoid using this on untrusted or public networks.

## License

Add your preferred license here (e.g. MIT).
