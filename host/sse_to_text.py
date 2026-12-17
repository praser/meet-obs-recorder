"""Converts Speaches' SSE transcription stream (stream=true) into plain text, one segment per line."""
import json
import sys


def main(stdin=sys.stdin, stdout=sys.stdout):
    wrote = False
    done_text = None
    for line in stdin:
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        kind = event.get("type", "")
        if "error" in kind:
            print(f"erro do servidor: {event}", file=sys.stderr)
            return 1
        if kind == "transcript.text.delta":
            text = (event.get("delta") or "").strip()
            if text:
                stdout.write(text + "\n")
                stdout.flush()
                wrote = True
        elif kind == "transcript.text.done":
            done_text = (event.get("text") or "").strip()
    if not wrote and done_text:
        stdout.write(done_text + "\n")
        wrote = True
    if not wrote and done_text is None:
        print("nenhum evento de transcrição recebido", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
