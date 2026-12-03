# Heartbeat

This file is a template for an optional scheduled briefing. The service currently handles incoming requests and does not run a heartbeat loop.

If a timer is configured, use it for an explicit, read-only request such as checking upcoming events, urgent unread mail, or overdue tasks. Deliver a short Russian summary to the owner. Use the existing A2A health endpoint for uptime monitoring. Keep the timer and its delivery destination in the deployment configuration.
