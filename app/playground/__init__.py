"""Playground: the public demo where a prospect tries the receptionist.

Not a channel. It is a *client* of the channels — it puts a visitor in front of
the same orchestrator the web widget and the phone use — but it holds itself to
the channel rule anyway: no prompt text, no model call, nothing the core does
not already do. `tests/test_channel_isolation.py` enforces that here too.
"""
