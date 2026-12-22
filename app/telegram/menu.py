"""The bot's command menu (Telegram's "/" Menu button), set via ``setMyCommands`` when the
webhook is registered. Commands are lowercase ``[a-z0-9_]{1,32}``; descriptions 3-256 chars."""

BOT_COMMANDS: list[tuple[str, str]] = [
    ("tasks", "Pending tasks"),
    ("today", "Due today, overdue and today's schedule"),
    ("briefing", "A short daily briefing"),
    ("new", "Start a new conversation"),
    ("status", "Connection status"),
    ("help", "What I can do"),
    ("unlink", "Disconnect this Telegram account"),
]
