# Session-local level service

This application manages ten levels such as the brightness settings on a
control panel. One process serves one session over standard input and output.
Each resource starts absent and disappears when the process exits. No files,
network grants or background workers are needed.

Run a create, read and delete session from the repository root.

```sh
{
  printf 'PUT /levels/2 HTTP/1.1\r\nHost: local\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n75'
  printf 'GET /levels/2 HTTP/1.1\r\nHost: local\r\n\r\n'
  printf 'DELETE /levels/2 HTTP/1.1\r\nHost: local\r\n\r\n'
} | ./crank run --backend native applications/json_service/main.crk
```

All three response bodies are the JSON number `75`. Use the response
`Content-Length` to find the start of the next message.

| Operation | Success |
| --- | --- |
| PUT | Creates a level (201) or replaces it (200) and returns its new value |
| GET | Returns the current value (200) |
| DELETE | Removes a level and returns its former value (200) |

The wire format is a deliberately small HTTP/1.1 subset. Use exactly the
header names, order, spacing and CRLF endings above. The path ends in a
single digit from 0 to 9. Only PUT takes a body. Its decimal byte count
must be 1 through 32 without leading zeros. Supply a JSON unsigned integer
from 0 through 100. Separate writes can split any request, and one write can
carry several requests.

Errors have a JSON body such as `{"error":"missing_level"}`. Missing levels
(404) and invalid values (422) leave state unchanged and allow another request.
Invalid syntax or truncation (400), oversized bodies (413) and headers
exceeding 128 bytes (431) end the session. The service uses fixed scratch
arrays and never searches for a new message boundary after a framing error.

Run the parser and session tests with the following commands.

```sh
./crank test applications/json_service/main.crk --backend all
python3 -m unittest discover -s tests -p 'test_json_service.py'
```
