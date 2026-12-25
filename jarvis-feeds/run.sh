#!/bin/sh
# exec so Python becomes the container's main process and receives
# SIGTERM from the Supervisor directly (feeds.py handles it for a
# prompt, clean shutdown).
exec python3 /app/feeds.py
