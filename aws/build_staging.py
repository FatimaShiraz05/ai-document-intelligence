"""Build dist/lambda.zip for the staging function (python3.12, x86_64, Linux) on any OS, without Docker.

Usage: python aws/build_staging.py          (run `npm run build` in frontend/ first)
  1. pip downloads Linux wheels for requirements.txt + mangum into a clean folder
  2. the app code and the built web pages (frontend/out) are added; no database, no data, no secrets
Prints the zip's SHA-256 so the uploaded package can be checked.
"""
import hashlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build" / "lambda"
DIST = ROOT / "dist"
CODE = ["app.py", "lambda_app.py", "docintel", "config/fields.json", "snowflake", "frontend/out"]
SKIP = ("__pycache__", "*.pyc", ".pytest_cache")


def main():
    if not (ROOT / "frontend" / "out" / "index.html").exists():
        sys.exit("frontend/out is missing: run `npm run build` in frontend/ first")
    shutil.rmtree(BUILD, ignore_errors=True)
    BUILD.mkdir(parents=True)
    reqs = [line.strip() for line in (ROOT / "requirements.txt").read_text().splitlines() if line.strip()] + ["mangum>=0.19"]
    if shutil.which("uv"):                       # uv venvs have no pip
        cmd = ["uv", "pip", "install", "-q", "--target", str(BUILD), "--python-platform", "x86_64-manylinux2014",
               "--python-version", "3.12", "--only-binary", ":all:", *reqs]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "-q", "--target", str(BUILD), "--platform", "manylinux2014_x86_64",
               "--implementation", "cp", "--python-version", "3.12", "--only-binary=:all:", "--upgrade",
               "--timeout", "120", "--retries", "5", *reqs]
    subprocess.run(cmd, check=True)
    for item in CODE:
        src, dst = ROOT / item, BUILD / item
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*SKIP), dirs_exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    DIST.mkdir(exist_ok=True)
    out = DIST / "lambda.zip"
    out.unlink(missing_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(BUILD.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                z.write(f, f.relative_to(BUILD).as_posix())
    print(f"{out} {out.stat().st_size // 1024} KB sha256 {hashlib.sha256(out.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
