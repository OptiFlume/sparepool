"""Run one slice of an eval set through a local Ollama model, and score it.

    python3 ollama_eval.py prompts.jsonl SLICE SLICES

prompts.jsonl has one {"id": ..., "prompt": ..., "expect": ...} per line.
This piece takes every SLICES-th line starting at SLICE (0-based), asks the
model in $OLLAMA_MODEL (default qwen2.5:0.5b) through Ollama on this machine,
and counts an answer as right when it contains `expect` (case ignored).
Answers go to $SPAREPOOL_OUT/answers-SLICE.jsonl when that is set.
Python 3.9 or later, nothing else; Ollama must be running on the machine.
"""
import json
import os
import socket
import sys
import time
import urllib.parse
import urllib.request

MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:0.5b")
OLLAMA = os.environ.get("OLLAMA_HOST") or "127.0.0.1:11434"
if "://" not in OLLAMA:                               # Ollama's own setting is often just host:port
    OLLAMA = "http://" + OLLAMA
_where = urllib.parse.urlsplit(OLLAMA)
if _where.hostname in ("0.0.0.0", "::"):              # where Ollama listens, not where to ask it
    OLLAMA = "%s://127.0.0.1:%s" % (_where.scheme, _where.port or 11434)
OLLAMA = OLLAMA.rstrip("/")


def ask(prompt):
    body = json.dumps({"model": MODEL, "prompt": prompt, "stream": False,
                       "options": {"temperature": 0}}).encode()
    request = urllib.request.Request(OLLAMA + "/api/generate", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=600) as r:
        return json.load(r)["response"]


def main(path, part, parts):
    with open(path) as f:
        cases = [json.loads(line) for line in f if line.strip()][part::parts]
    folder = os.environ.get("SPAREPOOL_OUT") or "."
    right = 0
    start = time.monotonic()
    with open(os.path.join(folder, "answers-%d.jsonl" % part), "w") as out:
        for case in cases:
            answer = ask(case["prompt"])
            ok = case["expect"].lower() in answer.lower()
            right += ok
            out.write(json.dumps({"id": case["id"], "ok": ok, "answer": answer, "model": MODEL,
                                  "machine": socket.gethostname()}) + "\n")
    print("%s: %d of %d right in %.0f s on %s" % (MODEL, right, len(cases), time.monotonic() - start,
                                                 socket.gethostname()))


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))
