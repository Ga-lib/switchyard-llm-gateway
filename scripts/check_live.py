"""Ask the deployed demo two real questions, the second one with Groq broken.

python scripts/check_live.py https://switchyard-gq71.onrender.com
"""

import json
import sys
import time

import httpx


def ask(client: httpx.Client, broken: str = "") -> str:
    headers = {"X-Switchyard-Break": broken} if broken else {}
    question = {"question": "What does a red railway signal mean?"}
    started = time.perf_counter()
    first = 0.0
    text = ""
    with client.stream("POST", "/demo/chat", json=question, headers=headers) as reply:
        if reply.status_code != 200:
            sys.exit(f"Status {reply.status_code}: {reply.read().decode()}")
        tried = reply.headers["x-switchyard-attempts"]
        for line in reply.iter_lines():
            if line.startswith("data: ") and line != "data: [DONE]":
                event = json.loads(line[6:])
                if event.get("error"):
                    sys.exit(f"The stream broke: {event}")
                for choice in event.get("choices") or []:
                    text += choice["delta"].get("content") or ""
                if text and not first:
                    first = time.perf_counter() - started
    print(f"| {broken or 'nothing'} | {tried} | {first:.1f} s | {text.strip()} |")
    if not text.strip():
        sys.exit("The answer was empty.")
    return tried


def main() -> None:
    # A sleeping free service needs about a minute to wake up.
    with httpx.Client(base_url=sys.argv[1], timeout=120) as client:
        for path in ("/readyz", "/", "/static/app.js", "/status"):
            client.get(path).raise_for_status()
        print("| Broken | Tried | First word | Answer |\n| --- | --- | --- | --- |")
        ask(client)
        tried = ask(client, "groq")
        if not tried.startswith("groq=simulated_outage, ") or not tried.endswith("=ok"):
            sys.exit(f"Expected a fallback, got: {tried}")


if __name__ == "__main__":
    main()
