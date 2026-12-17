import io
import json
import unittest

import sse_to_text


def run(lines):
    out = io.StringIO()
    code = sse_to_text.main(io.StringIO("\n".join(lines) + "\n"), out)
    return code, out.getvalue()


def event(**payload):
    return "data: " + json.dumps(payload, ensure_ascii=False)


class SseToTextTest(unittest.TestCase):
    def test_deltas_become_trimmed_lines(self):
        code, out = run([
            event(type="transcript.text.delta", delta=" Bom dia a todos."), "",
            event(type="transcript.text.delta", delta=" Vamos começar. "), "",
            event(type="transcript.text.done", text=""),
        ])
        self.assertEqual(code, 0)
        self.assertEqual(out, "Bom dia a todos.\nVamos começar.\n")

    def test_ignores_noise_lines(self):
        code, out = run([": keep-alive", "event: message", event(type="transcript.text.delta", delta="Oi"), "data: [DONE]"])
        self.assertEqual((code, out), (0, "Oi\n"))

    def test_done_text_used_only_without_deltas(self):
        self.assertEqual(run([event(type="transcript.text.done", text=" Tudo junto. ")]), (0, "Tudo junto.\n"))
        code, out = run([event(type="transcript.text.delta", delta="A"), event(type="transcript.text.done", text="A")])
        self.assertEqual(out, "A\n")

    def test_error_event_fails(self):
        code, _ = run([event(type="error", message="model not found")])
        self.assertEqual(code, 1)

    def test_no_events_fails(self):
        self.assertEqual(run([""])[0], 1)


if __name__ == "__main__":
    unittest.main()
