#!/command/with-contenv sh
# with-contenv is required under s6-overlay v3: without it the service
# runs with a scrubbed environment and never sees SUPERVISOR_TOKEN,
# which the Supervisor injects into the container environment only
# (v0.1.1 exited on startup for exactly this).
# exec so Python becomes the container's main process and receives
# SIGTERM from the Supervisor directly (feeds.py handles it for a
# prompt, clean shutdown).
exec python3 /app/feeds.py
