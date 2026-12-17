"""Exercise the editor request boundary with real interpreter execution."""
import base64
import io
import json
from pathlib import Path
import unittest

from crank_lang.tooling.playground import Handler


ECHO = '''import "core:io"

error Error { include io.Error }

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    with IO = stdio(host) {
        let data = try io.read_all(mut heap)
        try io.write_all(data)
        let rest = try io.read_all(mut heap)
        assert_equal(rest.len, 0)
    }
    return
}
'''


class PlaygroundInputTests(unittest.TestCase):
    def request(self, source, **fields):
        body = json.dumps({'source': source, 'action': 'run', **fields}).encode()
        handler = object.__new__(Handler)
        handler.path = '/evaluate'
        handler.headers = {'Content-Length': str(len(body))}
        handler.rfile = io.BytesIO(body)
        responses = []
        handler.respond = lambda status, data: responses.append((status, data))
        handler.do_POST()
        self.assertEqual(len(responses), 1)
        return responses[0]

    def test_expression_input_reaches_run(self):
        source = (Path(__file__).resolve().parents[1] / 'examples/expression-evaluator.crk').read_text()
        status, result = self.request(source, input='1 + 2 * 3\n(8 - 3) * 2\n')
        self.assertEqual(status, 200)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['stdout'], '2 17\n')

    def test_utf8_stream_is_consumed_and_reset_per_request(self):
        text = 'hé\0🙂\n'
        for _ in range(2):
            status, result = self.request(ECHO, input=text)
            self.assertEqual(status, 200)
            self.assertTrue(result['ok'], result)
            self.assertEqual(base64.b64decode(result['stdout_base64']), text.encode())

    def test_missing_input_is_empty_and_non_text_is_rejected(self):
        status, result = self.request(ECHO)
        self.assertEqual(status, 200)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['stdout'], '')
        for value in (None, 42, ['input']):
            with self.subTest(value=value):
                status, result = self.request(ECHO, input=value)
                self.assertEqual(status, 400)
                self.assertEqual(result['error'], 'Input must be UTF-8 text')
