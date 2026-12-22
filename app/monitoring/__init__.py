"""Phase 6 proactive monitoring: observed changes, importance, notify-once.

``service.MonitoringService`` records ``external_changes`` (deduplicated) and notifies them
under quiet hours, a daily cap and digests; ``importance`` holds the pure rules; ``jobs`` has
the automation handlers ``run_google_sync``, ``run_scan`` and ``run_weather``.
"""
