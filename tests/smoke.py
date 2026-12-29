from pathlib import Path
import subprocess
import sys
import shutil

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".smoke"
shutil.rmtree(OUT, ignore_errors=True)
sys.path.insert(0, str(ROOT))
from tests.fixtures import write_basic_corpus

data = OUT / "input"
write_basic_corpus(data)
result = subprocess.run(
    [sys.executable, "-m", "emr_pipeline", "run", "--input", str(data),
     "--out", str(OUT / "out"), "--state", str(OUT / "state")],
    cwd=ROOT, text=True, capture_output=True,
)
print("exit", result.returncode)
print("stdout", result.stdout)
print("stderr", result.stderr)
if result.returncode == 0:
    for name in ("patients.jsonl", "encounters.jsonl", "observations.jsonl",
                 "quarantine.jsonl"):
        print("---", name)
        print((OUT / "out" / name).read_text())
    print("--- manifest")
    print((OUT / "out" / "manifest.json").read_text())
