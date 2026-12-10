# AI evals on local models

Run an eval set through open models on the Apple Silicon Macs you already have,
in slices, while they sit idle.

**Where prompts and answers go.** No model vendor sees them. They go to the
machines in your pool and through the scheduler you use: `--ship` uploads the
project (the prompts included) to the scheduler, and results come back through
it, which keeps both for a while. On the hosted coordinator
(`pool.sparepool.dev`) that means its operator could read them. To keep
everything in your house, [run your own scheduler](../../README.md#run-your-own-scheduler).

Replaces: hosted inference for open models, priced per token (Together AI,
Qwen3.5 9B: $0.17 per million input tokens, $0.25 per million output). Prices
and sources: [README](README.md#what-it-replaces-and-what-that-costs).

A local model is not a hosted frontier model. Use this for open models you
would run anyway, for regression evals between versions, and for evals whose
prompts should not go to a model vendor.

## Ollama

**Ran here.** 12 prompts in 3 slices through `qwen2.5:0.5b`; 10 of 12 right
(it answered 64 for 7 × 8, and Florence for the capital of Italy).

Copy [`scripts/ollama_eval.py`](scripts/ollama_eval.py) (Python's standard
library only) into a folder with a `prompts.jsonl` of one
`{"id": ..., "prompt": ..., "expect": ...}` per line, and commit both.

```sh
sparepool submit --ship --cwd . --direct --os darwin --name evals --need-gb 2 \
  --cmd 'python3 ollama_eval.py prompts.jsonl 0 3' \
  --cmd 'python3 ollama_eval.py prompts.jsonl 1 3' \
  --cmd 'python3 ollama_eval.py prompts.jsonl 2 3' \
  --wait --results ./out
cat out/*/answers-*.jsonl
```

Each piece takes every third prompt, asks the model through Ollama on its own
machine, and writes one line per answer: the id, right or not, the answer, the
model and the machine.

- Each lending Mac needs Ollama running and the model pulled once
  (`ollama pull qwen2.5:0.5b`). Another model: `OLLAMA_MODEL=llama3.2:3b python3 ollama_eval.py ...`.
- `--need-gb` should cover the model: Ollama loads it into the Mac's memory,
  outside the piece. A 0.5B model needs well under 1 GB; an 8B model about 5 GB.
- Grading here is "the answer contains the expected text". Put your own grader
  in the script; a second piece can grade with a bigger model.

## MLX

**Not run here:** `mlx-lm` was not installed on the test Mac.

The same idea with Apple's MLX, which runs models on the Mac's GPU, one prompt per piece:

```sh
sparepool submit --ship --cwd . --direct --os darwin --name evals-mlx --need-gb 4 \
  --setup 'python3 -m venv .venv && .venv/bin/pip install -q mlx-lm' \
  --cmd '.venv/bin/mlx_lm.generate --model mlx-community/Qwen2.5-0.5B-Instruct-4bit --prompt "$(sed -n 1p prompts.txt)" > "$SPAREPOOL_OUT/1.txt"' \
  --cmd '.venv/bin/mlx_lm.generate --model mlx-community/Qwen2.5-0.5B-Instruct-4bit --prompt "$(sed -n 2p prompts.txt)" > "$SPAREPOOL_OUT/2.txt"' \
  --wait --results ./out
```

- MLX runs on Apple Silicon only (`--os darwin`, M1 or later).
- The model downloads once per Mac into Hugging Face's cache.
