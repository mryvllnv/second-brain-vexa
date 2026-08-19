"""Teams-native replacement for the Slack prompt/dispatch/plan/queue/cleanup surface (see
teams/bot.py for the entry point and setup instructions). Mirrors src/vexa_poc/slack/ module for
module, reusing every channel-agnostic core piece (VexaClient, WatchStateStore, run_cleanup) as-is.
"""
