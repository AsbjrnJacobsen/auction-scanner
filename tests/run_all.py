"""Runs every tests/test_*.py in its own process and adds up the result.

    python tests/run_all.py
"""
import re
import subprocess
import sys
from pathlib import Path

ok = failed = 0
broken = []
for path in sorted(Path(__file__).parent.glob("test_*.py")):
    run = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    file_ok = len(re.findall(r"^OK: ", run.stdout, re.M))
    file_failed = len(re.findall(r"^FAIL: ", run.stdout, re.M))
    ok, failed = ok + file_ok, failed + file_failed
    print(f"{path.name:36} {file_ok} passed, {file_failed} failed")
    if run.returncode != 0 or file_failed or not file_ok:
        broken.append(path.name)
        print(run.stdout[-3000:], run.stderr[-3000:])

print(f"\n{ok} passed, {failed} failed" + (f" - see {', '.join(broken)}" if broken else ""))
sys.exit(1 if broken else 0)
