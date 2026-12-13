"""Disabled legacy calendar patch.

index.html already renders the dynamic multi-month calendar directly from live
Supabase schedules data. Keeping this script as a no-op prevents GitHub Actions
from overwriting newer index.html calendar UI changes on dashboard-sync updates.
"""

print("Legacy calendar patch disabled; leaving index.html unchanged.")
