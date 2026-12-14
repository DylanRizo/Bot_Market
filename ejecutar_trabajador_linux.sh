#!/bin/bash
# Lo lanza systemd en el servidor Linux (ver marketplacebot.service), igual que
# launchd lo lanza en la Mac y la tarea programada en Windows. El trabajador
# necesita la pantalla virtual :99 que levanta xvfb.service.
cd "$(dirname "$0")" || exit 1
export PYTHONIOENCODING=utf-8
export PYTHONUNBUFFERED=1
export DISPLAY="${DISPLAY:-:99}"
exec ./.venv/bin/python marketplace_scheduler_worker.py "$@"
