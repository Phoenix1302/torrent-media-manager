"""Run via stdin inside the production image with --network none and no volumes."""

import importlib.util
import os
import re
import subprocess
import tempfile
import time

import requests

import config

assert importlib.util.find_spec("pytest") is None
assert os.getuid() != 0
url = "http://127.0.0.1:8000"
with tempfile.TemporaryDirectory() as root:
    app = subprocess.Popen(["uvicorn", "main:app"], env=dict(os.environ, DB_PATH=root + "/test.db"))
    try:
        for _ in range(100):
            try:
                health = requests.get(url + "/api/health", timeout=2).json()
                break
            except requests.ConnectionError:
                time.sleep(0.1)
        assert health["version"] == config.APP_VERSION and health["status"] == "ok"
        page = requests.get(url).text
        assert config.APP_VERSION in page and "__VERSION__" not in page
        paths = re.findall(r'"(/static/[^" ]+)"', page)
        assert len(paths) >= 5
        for path in paths:
            assert requests.get(url + path).ok, path
        assert requests.get(url + "/api/health/ready").status_code == 503
        print("Health, unavailable dependencies, version, HTML and static assets OK:", paths)
    finally:
        app.terminate()
        app.wait(timeout=10)
