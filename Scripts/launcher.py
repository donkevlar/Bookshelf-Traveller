#!/usr/bin/env python3
"""
Bookshelf Traveller Combined Launcher
Runs both the Discord bot and the Web UI concurrently
"""

import asyncio
import logging
import os
import sys
import signal
import threading
from multiprocessing import Process
from multiprocessing.connection import wait

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(levelname)-5s - %(asctime)s - %(name)s : %(message)s',
    datefmt='%H:%M:%S'
)
logger = logging.getLogger("launcher")


def run_webui():
    """Run the FastAPI web UI server"""
    import uvicorn
    from webui import app
    
    host = os.getenv("WEBUI_HOST", "0.0.0.0")
    port = int(os.getenv("WEBUI_PORT", "8080"))
    
    logger.info(f"Starting Web UI on {host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")


def run_bot():
    """Run the Discord bot"""
    import runpy
    # Run main.py as a script (executes __main__ block)
    runpy.run_path('main.py', run_name='__main__')


def run_service(target):
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    target()


def stop_services(processes):
    unreaped = []
    for process in processes:
        if process.pid is not None and process.is_alive():
            process.terminate()
    for process in processes:
        if process.pid is None:
            continue
        process.join(timeout=5)
        if process.is_alive():
            logger.warning("Killing service %s after shutdown timeout", process.name)
            process.kill()
            process.join(timeout=5)
        if process.is_alive():
            logger.error("Service %s could not be reaped", process.name)
            unreaped.append(process.name)
    if unreaped:
        raise RuntimeError("Could not stop services: " + ", ".join(unreaped))


def main_launcher():
    """Main launcher that coordinates both services"""
    webui_enabled = os.getenv("WEBUI_ENABLED", "true").lower() in ("1", "true", "yes")
    bot_enabled = os.getenv("BOT_ENABLED", "true").lower() in ("1", "true", "yes")
    
    processes = []
    
    logger.info("=" * 60)
    logger.info("   BOOKSHELF TRAVELLER LAUNCHER")
    logger.info("=" * 60)
    
    # A fork callback can swallow exceptions raised during Process.start().
    shutdown_requested = False

    def shutdown_handler(signum, frame):
        nonlocal shutdown_requested
        shutdown_requested = True

    previous_handlers = {
        sig: signal.signal(sig, shutdown_handler)
        for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        for enabled, target, name in (
            (webui_enabled, run_webui, "WebUI"),
            (bot_enabled, run_bot, "Bot"),
        ):
            if shutdown_requested:
                break
            logger.info("%s: %s", name, "ENABLED" if enabled else "DISABLED")
            if enabled:
                process = Process(target=run_service, args=(target,), name=name)
                processes.append(process)
                process.start()
        while processes and not shutdown_requested:
            ready = wait([process.sentinel for process in processes], timeout=0.25)
            if shutdown_requested:
                break
            for process in processes:
                if process.sentinel in ready:
                    process.join()
                    logger.error("Service %s exited unexpectedly with code %s",
                                 process.name, process.exitcode)
                    raise SystemExit(process.exitcode if process.exitcode > 0 else 1)
    except KeyboardInterrupt:
        shutdown_requested = True
    finally:
        for sig in previous_handlers:
            signal.signal(sig, signal.SIG_IGN)
        try:
            if shutdown_requested:
                logger.info("Received shutdown signal, stopping services...")
            stop_services(processes)
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)


if __name__ == "__main__":
    main_launcher()
    
