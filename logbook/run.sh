#!/usr/bin/with-contenv bashio

# Create persistent storage directory
mkdir -p /data/logbook

# Start the web application. exec makes Python the process that receives the
# stop signal, so the app shuts down cleanly when Home Assistant stops it.
exec python3 /app/app.py
