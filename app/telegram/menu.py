"""The bot's command menu (Telegram's "/" Menu button), set via ``setMyCommands`` when the
webhook is registered. Commands are lowercase ``[a-z0-9_]{1,32}``; descriptions 3-256 chars."""

BOT_COMMANDS: list[tuple[str, str]] = [
    ("tasks", "Pending tasks"),
    ("today", "Due today, overdue, today's plan and reminders"),
    ("briefing", "A short daily briefing"),
    ("plan", "Today's plan"),
    ("week", "This week's plan"),
    ("reminders", "Upcoming reminders"),
    ("new", "Start a new conversation"),
    ("status", "Connection status"),
    ("help", "What I can do"),
    ("unlink", "Disconnect this Telegram account"),
]
