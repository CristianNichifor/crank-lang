// The server owns every input and output buffer for the duration of one call.
package main

import "C"
import (
	"bufio"
	"bytes"
	"context"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"
	"unsafe"

	"github.com/jackc/pgx/v5/pgxpool"
)

var app = os.Getenv("REACTOR_APP")
var database = sync.OnceValues(func() (*pgxpool.Pool, error) {
	return pgxpool.New(context.Background(), os.Getenv("DATABASE_URL"))
})

func dispatch(raw []byte, route int, valid bool) (int, []byte) {
	r, err := http.ReadRequest(bufio.NewReader(bytes.NewReader(raw)))
	if err != nil {
		return 400, []byte(`{"error":"bad request"}`)
	}
	defer r.Body.Close()
	if len(r.Header.Values("Authorization")) > 1 {
		return 400, []byte(`{"error":"duplicate authorization"}`)
	}
	pool, err := database()
	if err != nil {
		return 503, []byte(`{"error":"database unavailable"}`)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	switch app {
	case "feed":
		if route < 1 || route > 5 {
			return 404, []byte(`{"error":"not found"}`)
		}
		return feed(ctx, pool, r, route, valid)
	case "conduit":
		if route < 11 || route > 29 || strings.Contains(strings.ToLower(r.URL.EscapedPath()), "%2f") {
			return problem(404)
		}
		return conduit(ctx, pool, r, route, valid)
	}
	return 503, []byte(`{"error":"unknown service"}`)
}

//export serve
func serve(request *C.char, length C.size_t, route, valid C.int, dst *C.char, capacity C.size_t, status *C.int) C.int {
	code, body := dispatch(unsafe.Slice((*byte)(unsafe.Pointer(request)), int(length)), int(route), valid != 0)
	if len(body) > int(capacity) {
		return -1
	}
	*status = C.int(code)
	return C.int(copy(unsafe.Slice((*byte)(unsafe.Pointer(dst)), int(capacity)), body))
}

func main() {}
