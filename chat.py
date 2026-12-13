"""Local GGUF chat. Run python chat.py --check for a two-engine smoke test."""
import argparse
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import time
import urllib.request
from contextlib import contextmanager

ROOT = Path.home() / ".lmstudio/extensions/backends"
DEFAULT = Path(r"F:\.lmstudio\models\Granite-4.2-8B-Uncensored\Granite-4.2-8B-Uncensored-xCloud-Q4_K_M.gguf")
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@contextmanager
def server(engine, model, version):
    env = os.environ.copy()
    if engine in ("vulkan", "rocm"):
        tag = "amd-rocm" if engine == "rocm" else engine
        exe = ROOT / f"llama.cpp-win-x86_64-{tag}-avx2-{version}/llama-server.exe"
        if engine == "rocm":
            env["PATH"] = str(ROOT / "vendor/win-llama-rocm-vendor-v6/bin") + os.pathsep + env["PATH"]
    else:
        exe = Path(engine).resolve(strict=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    key = secrets.token_hex(20)
    args = [str(exe), "--host", "127.0.0.1", "--port", str(port),
            "--api-key", key, "-m", str(model), "-ngl", "99", "-c", "4096",
            "--alias", "local", "--jinja"]
    print(f"Loading {exe.parent.name} / {model.name}", flush=True)
    with open(exe.parent.name + ".log", "wb") as log:
        proc = subprocess.Popen(args, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"Server exited {proc.returncode}, see {log.name}")
                try:
                    req = urllib.request.Request(url + "/health", headers={"Authorization": "Bearer " + key})
                    with HTTP.open(req, timeout=2) as response:
                        if json.load(response).get("status") == "ok":
                            break
                except OSError:
                    time.sleep(.3)
            else:
                raise TimeoutError(log.name)
            yield url, key
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait()


def ask(endpoint, history, prompt):
    url, key = endpoint
    turn = {"role": "user", "content": prompt}
    payload = dict(model="local", messages=history + [turn], temperature=0, max_tokens=512)
    req = urllib.request.Request(url + "/v1/chat/completions", json.dumps(payload).encode(),
                                 {"Content-Type": "application/json", "Authorization": "Bearer " + key})
    with HTTP.open(req, timeout=180) as response:
        answer = json.load(response)["choices"][0]["message"]["content"]
    if not answer:
        raise ValueError("Empty reply")
    history.extend([turn, {"role": "assistant", "content": answer}])
    print(answer, flush=True)
    return answer


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, default=DEFAULT)
    parser.add_argument("--version", default="2.86.1")
    parser.add_argument("--engine", default="vulkan", help="vulkan, rocm or path to llama-server.exe")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    model = args.model.resolve(strict=True)
    history = []
    if args.check:
        code = secrets.token_hex(4)
        with server("vulkan", model, args.version) as endpoint:
            ask(endpoint, history, f"Remember the code {code}. Reply only OK.")
        with server("rocm", model, args.version) as endpoint:
            result = ask(endpoint, history, "What was the code? Reply with only the code.")
        if code not in result:
            raise RuntimeError("Recall failed")
        print("PASS")
        return
    engine = args.engine
    while True:
        with server(engine, model, args.version) as endpoint:
            print("/switch vulkan | /switch rocm | /switch <exe path> | /clear | /quit")
            while True:
                line = input("> ").strip()
                if line == "/quit":
                    return
                if line == "/clear":
                    history.clear()
                elif line.startswith("/switch "):
                    engine = line[8:].strip().strip('"')
                    break
                elif line:
                    ask(endpoint, history, line)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        pass
