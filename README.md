# Discord Conversation Catalog

A zero-dependency, self-hosted local scanner and LAN-accessible web interface for cataloging Discord conversations by user, channel, tags, and full-text search.

## Features
- **Multi-Format Local Scanner**:
  - **Official Discord Data Packages** — scan `.zip` archives directly or extracted folders (supports both `messages.json` and legacy `messages.csv`).
  - **DiscordChatExporter** — `.json`, `.csv`, and `.txt` exports.
  - **Generic Chat Logs** — `.json`, `.ndjson`, `.csv`, and timestamped `.txt` transcripts.
- **User-Centric Catalog**:
  - Automatically groups every discovered user with message counts, active channels, first/last seen timestamps, custom tags, and notes.
  - Click any user to see every conversation they participated in and browse their messages.
- **Conversation Organization**:
  - Filter by user, channel type (`DM`, `GROUP_DM`, `SERVER_CHANNEL`, `THREAD`), category, tags, or starred status.
  - Export any conversation to JSON or CSV from the web UI.
- **Instant Full-Text Search**: Powered by SQLite FTS5 with highlighted snippets and date-range filters.
- **Connect From Another Computer**:
  - Binds to `0.0.0.0:8765` so any computer, tablet, or phone on your local network (or Tailscale VPN) can connect.
  - Built-in optional **Passcode Lock** (`--passcode`) and **Read-Only Mode** (`--read-only`).
  - Upload export files directly from another computer's browser.

## Quick Start

Double-click `start.bat`, or run from PowerShell:

```powershell
cd "C:\ALL MY BACKUPS\Antigravity_Projects\discord-conversation-catalog"
python server.py --host 0.0.0.0 --port 8765
```

### Recommended: Require a Passcode for Remote Access
```powershell
python server.py --host 0.0.0.0 --port 8765 --passcode "my-secret-pin"
```

### Optional: Read-Only Mode (for viewing from other PCs without allowing edits)
```powershell
python server.py --host 0.0.0.0 --port 8765 --passcode "my-secret-pin" --read-only
```

### Optional: Auto-Scan a Folder or Zip on Startup
```powershell
python server.py --scan "C:\Users\YourName\Downloads\package.zip"
```

## Connecting From Another Computer

1. When `server.py` starts, it prints your host PC's LAN address, e.g.:
   `Other PCs/LAN: http://192.168.1.50:8765`
2. Open that URL in a browser on any other computer on the same Wi-Fi/LAN.
3. **Windows Firewall (if another PC cannot connect):** Run this once in an elevated PowerShell window on the host PC to allow TCP port `8765` on Private networks:
   ```powershell
   New-NetFirewallRule -DisplayName "Discord Conversation Catalog" -Direction Inbound -Protocol TCP -LocalPort 8765 -Profile Private -Action Allow
   ```
4. **Accessing outside your home network:** Do not port-forward HTTP directly to the public internet. Instead, install [Tailscale](https://tailscale.com/) on both computers and connect using your host PC's Tailscale IP (`http://100.x.y.z:8765`) with `--passcode` enabled.

## Getting Your Discord Conversations Locally
- **Official Discord Data Package:** Discord Settings → *Privacy & Safety* → *Request all of my Data*. Discord emails you a `.zip` file — point the scanner straight at that `.zip` file!
- **DiscordChatExporter:** Export any server channel or DM as `.json` (recommended for richest user/attachment metadata) or `.csv` into a local folder, then add that folder in the **Scanner & LAN** tab.
