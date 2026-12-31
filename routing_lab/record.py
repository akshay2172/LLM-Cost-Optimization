"""Optional CPU inference, offline and restricted to the two named GGUF files."""

import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path

from .corpus import MODELS, VERSIONS, digest, load_cases, request_for

WEIGHTS = {
    "small": (
        "qwen2.5-0.5b-instruct-q4_k_m.gguf",
        "74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db",
    ),
    "reference": (
        "qwen2.5-1.5b-instruct-q4_k_m.gguf",
        "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e",
    ),
}
CONFIG = {
    "context": 1024,
    "threads": 4,
    "seed": 37,
    "chat_format": "chatml",
    "repeat_penalty": 1.0,
    "temperature": 0.0,
    "max_tokens": 16,
}


def write_record(output, payload):
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)


def run(slot, directory, out):
    import llama_cpp

    destination = out / f"{slot}.json"
    if destination.exists():
        raise FileExistsError(f"Choose a fresh --out directory. Already present: {destination}")
    filename, checksum = WEIGHTS[slot]
    path = directory / filename
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != checksum:
            raise ValueError("Model weights do not match the pinned file")
    cases, fingerprint = load_cases()
    payload = {
        "model": slot,
        "sha256": checksum,
        "llama_cpp": llama_cpp.__version__,
        "config": CONFIG,
        "dataset": fingerprint,
        "responses": {},
    }
    with closing(
        llama_cpp.Llama(
            model_path=str(path),
            n_ctx=CONFIG["context"],
            n_threads=CONFIG["threads"],
            n_threads_batch=CONFIG["threads"],
            seed=CONFIG["seed"],
            chat_format=CONFIG["chat_format"],
            n_gpu_layers=0,
            verbose=False,
        )
    ) as model:
        for i, case in enumerate(cases, 1):
            runs = {}
            for variant in VERSIONS:
                chat = request_for(case, slot, variant)
                messages = [msg.model_dump() for msg in chat.messages]
                model.reset()
                result = model.create_chat_completion(
                    messages=messages,
                    temperature=chat.temperature,
                    seed=CONFIG["seed"],
                    repeat_penalty=CONFIG["repeat_penalty"],
                    max_tokens=chat.max_tokens,
                    stream=False,
                )
                choice = result["choices"][0]
                runs[variant] = {
                    "request": digest(chat.model_dump()),
                    "text": choice["message"]["content"] or "",
                    "finish": choice["finish_reason"],
                    "input_tokens": result["usage"]["prompt_tokens"],
                    "output_tokens": result["usage"]["completion_tokens"],
                }
            payload["responses"][case.key] = runs
            if i % 6 == 0:
                print(f"{slot}  {i}/{len(cases)} cases", flush=True)
    write_record(destination, payload)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", required=True, choices=MODELS)
    ap.add_argument("--weights", required=True, type=Path)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    run(args.model, args.weights, args.out)
