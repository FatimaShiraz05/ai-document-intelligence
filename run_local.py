"""Start the app on this computer with demo sign-in (fictional users, no passwords) and local private storage.

Usage: python run_local.py [port]      (default 8820). Never use demo sign-in on a server.
"""
import os
import sys

import uvicorn

os.environ["DOCINTEL_AUTH"] = "dev"
os.environ.setdefault("DOCINTEL_STORAGE", "local")
os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.getcwd())
ports = [a for a in sys.argv[1:] if a.isdigit()]
uvicorn.run("app:app", host="127.0.0.1", port=int(ports[0]) if ports else 8820)
