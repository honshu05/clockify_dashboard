# Decisions

The owner's answers. Read before asking; never ask twice.

| Date | Question | Decision | Why |
|---|---|---|---|
| 2026-12-25 | Desktop shell for local macOS app | Tauri v2 + SQLite (`rusqlite` bundled + Online Backup API), MIT/Apache-2.0 | Smallest native `.app` (13.3 MB), no terminal/server needed, commercial-friendly licenses |
| 2026-12-25 | Database rule exception (`04_TESTING.md` "never SQLite") | SQLite is the real production DB for this local macOS app | Single-user local `.db` with plug-in/plug-out snapshots; not a multi-tenant cloud web app |
| 2026-12-25 | Secrets & Clockify API credentials | Stored in macOS Keychain (`/usr/bin/security`), never in `.db` or `.app` | Plugging out and sharing a `.db` snapshot can never leak credentials |
