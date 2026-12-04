"""Check wheel contents, then install and exercise it outside the source tree.

Uses only the Python standard library. Does not collect market data or send mail.
The installed web server reads an empty temporary runtime, not production data.
"""
import argparse
import configparser
from email.parser import Parser
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
import venv
from zipfile import BadZipFile, ZipFile

REQUIRED_FILES = {
    "ashare_monitor/__init__.py", "ashare_monitor/cli.py", "ashare_monitor/web.py",
    "ashare_monitor/templates/email.html", "ashare_monitor/resources/calendar-2026.json",
    *["ashare_monitor/web_static/" + name for name in ("index.html", "styles.css", "app.js", "icons.svg")],
}
ENTRY_POINTS = {"ashare-monitor": "ashare_monitor.cli:main",
                "ashare-monitor-web": "ashare_monitor.web:main"}


def inspect_wheel(wheel):
    with ZipFile(wheel) as archive:
        names = set(archive.namelist())
        missing = REQUIRED_FILES - names
        if missing:
            raise ValueError("Wheel missing required files: " + ", ".join(sorted(missing)))
        metadata_files = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata_files) != 1:
            raise ValueError("Wheel must contain exactly one distribution metadata file")
        metadata = Parser().parsestr(archive.read(metadata_files[0]).decode("utf-8"))
        if metadata["Name"] != "ashare-opening-monitor" or not metadata["Version"]:
            raise ValueError("Wrong package metadata (possibly an obsolete setuptools UNKNOWN build)")
        entries = configparser.ConfigParser()
        entries.read_string(archive.read(metadata_files[0].replace("METADATA", "entry_points.txt")).decode("utf-8"))
        for name, target in ENTRY_POINTS.items():
            if entries.get("console_scripts", name, fallback=None) != target:
                raise ValueError("Missing or incorrect console entry point: " + name)
        return {"name": metadata["Name"], "version": metadata["Version"],
                "required_resources_present": True, "entry_points": list(ENTRY_POINTS)}


def smoke_install(wheel):
    with tempfile.TemporaryDirectory(prefix="ashare-wheel-check-") as temporary:
        root = Path(temporary)
        environment = root / "venv"
        venv.EnvBuilder(with_pip=True).create(environment)
        scripts = environment / ("Scripts" if os.name == "nt" else "bin")
        python = scripts / ("python.exe" if os.name == "nt" else "python")
        env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONHOME")}
        env["PYTHONUTF8"] = "1"
        def run(arguments):
            return subprocess.run(arguments, cwd=root, env=env, check=True, capture_output=True,
                                  text=True, encoding="utf-8", timeout=120)
        run([str(python), "-I", "-m", "pip", "--disable-pip-version-check", "install",
             "--no-index", "--no-deps", str(wheel.resolve())])
        suffix = ".exe" if os.name == "nt" else ""
        for name in ENTRY_POINTS:
            run([str(scripts / (name + suffix)), "--help"])
        imported = run([str(python), "-I", "-c", "import ashare_monitor; print(ashare_monitor.__file__)"])
        if environment.resolve() not in Path(imported.stdout.strip()).resolve().parents:
            raise ValueError("Smoke test imported the source tree instead of the installed wheel")
        config = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
        config.update(provider="demo", data_dir=str(root / "demo-data"), reports_dir=str(root / "demo-reports"))
        config["email"]["enabled"] = False
        config_path = root / "config.demo.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        demo = json.loads(run([str(scripts / ("ashare-monitor" + suffix)),
                               "--config", str(config_path), "demo"]).stdout)
        if demo.get("mode") != "demo" or not all(Path(demo[key]).is_file() for key in ("email_A", "email_B")):
            raise ValueError("Installed synthetic CLI did not generate both local previews")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        runtime = root / "empty-runtime"
        runtime.mkdir()
        with (root / "web.log").open("w+", encoding="utf-8") as log:
            process = subprocess.Popen([str(scripts / ("ashare-monitor-web" + suffix)),
                                        "--port", str(port), "--runtime-dir", str(runtime)],
                                       cwd=root, env=env, stdout=log, stderr=log)
            try:
                opener = build_opener(ProxyHandler({}))
                deadline = time.monotonic() + 15
                while True:
                    if process.poll() is not None:
                        log.seek(0)
                        raise RuntimeError("Installed web command exited: " + log.read())
                    try:
                        with opener.open("http://127.0.0.1:%s/api/dashboard" % port, timeout=1) as response:
                            data = json.load(response)
                        break
                    except (URLError, TimeoutError):
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Installed web server did not become ready within 15 seconds")
                        time.sleep(0.05)
                if data["database_available"] or not data["settings"]["read_only"]:
                    raise ValueError("Empty-runtime/read-only smoke test failed")
                for path in ("/", "/app.js", "/styles.css", "/icons.svg"):
                    with opener.open("http://127.0.0.1:%s%s" % (port, path), timeout=3) as response:
                        if response.status != 200 or not response.read():
                            raise ValueError("Installed static asset unavailable: " + path)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
        if list(runtime.iterdir()):
            raise ValueError("Read-only web smoke test unexpectedly wrote runtime data")
        return {"isolated_install": True, "outside_source_tree": True,
                "console_help": True, "synthetic_cli_and_previews": True,
                "web_http_and_assets": True, "runtime_unchanged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    args = parser.parse_args()
    try:
        result = inspect_wheel(args.wheel)
        result.update(smoke_install(args.wheel))
    except (OSError, ValueError, RuntimeError, KeyError, BadZipFile, subprocess.SubprocessError) as exc:
        print("Package verification failed: " + str(exc), file=sys.stderr)
        if isinstance(exc, subprocess.CalledProcessError):
            print(exc.stdout or "", file=sys.stderr)
            print(exc.stderr or "", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
