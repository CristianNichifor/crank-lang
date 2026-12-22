package main

import (
	"context"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

func feedTestToken(t *testing.T, claims jwt.MapClaims) string {
	t.Helper()
	t.Setenv("JWT_SECRET", "test-only-signing-key")
	token, err := jwt.NewWithClaims(jwt.SigningMethodHS256, claims).SignedString([]byte(os.Getenv("JWT_SECRET")))
	if err != nil {
		t.Fatal(err)
	}
	return "Bearer " + token
}

func TestFeedValidationBeforeDatabase(t *testing.T) {
	future := time.Now().Add(time.Hour).Unix()
	valid := feedTestToken(t, jwt.MapClaims{"sub": "1", "username": "reader", "exp": future})
	missingExp := feedTestToken(t, jwt.MapClaims{"sub": "1", "username": "reader"})
	badSubject := feedTestToken(t, jwt.MapClaims{"sub": 1, "username": "reader", "exp": future})
	for _, tc := range []struct {
		route               int
		path, auth, payload string
		validJSON           bool
		status              int
		reason              string
	}{
		{feedLike, "/posts/abc/like", "", "", false, 401, "missing bearer token"},
		{feedLike, "/posts/abc/like", valid, "", false, 400, "invalid post id"},
		{feedCreate, "/posts", missingExp, "{}", true, 401, "invalid or expired token"},
		{feedCreate, "/posts", badSubject, "{}", true, 401, "invalid token payload"},
		{feedCreate, "/posts", valid, "{", false, 400, "malformed JSON body"},
		{feedCreate, "/posts", valid, `{"body":3}`, true, 400, "body is required"},
		{feedCreate, "/posts", valid, `{"body":" \t"}`, true, 400, "body is required"},
		{feedCreate, "/posts", valid, `{"body":"` + strings.Repeat("ü", 501) + `"}`, true, 400, "body must be at most 500 characters"},
	} {
		r := httptest.NewRequest("POST", tc.path, strings.NewReader(tc.payload))
		r.Header.Set("Authorization", tc.auth)
		code, b := feed(context.Background(), nil, r, tc.route, tc.validJSON)
		if code != tc.status || string(b) != `{"error":"`+tc.reason+`"}` {
			t.Errorf("%s: got %d %s, expected %s", tc.path, code, b, tc.reason)
		}
	}
}

func TestFeedWireFormat(t *testing.T) {
	payload := strings.Repeat("ü", 500)
	r := httptest.NewRequest("POST", "/posts", strings.NewReader(`{"body":"  `+payload+` "}`))
	if text, err := feedBody(r, true); text != payload || err != "" {
		t.Fatal(err)
	}
	ts := time.Date(2026, 1, 1, 1, 1, 1, 999999999, time.FixedZone("east", 3600))
	_, b := feedJSON(200, feedPost{1, "text", feedTimestamp(ts), "author", 2})
	if string(b) != `{"id":1,"body":"text","created_at":"2026-01-01T00:01:01.999Z","author":"author","like_count":2}` {
		t.Fatal(string(b))
	}
}

// FEED_TEST_DATABASE_URL selects a local PostgreSQL database. The test only
// uses temporary tables on a single connection, discarded when the pool closes.
func TestFeedPostgres(t *testing.T) {
	url := os.Getenv("FEED_TEST_DATABASE_URL")
	if url == "" {
		t.Skip("set FEED_TEST_DATABASE_URL to run live feed tests")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	cfg, err := pgxpool.ParseConfig(url)
	if err != nil {
		t.Fatal(err)
	}
	cfg.MaxConns = 1
	cfg.ConnConfig.RuntimeParams["search_path"] = "pg_temp"
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	_, err = pool.Exec(ctx, `
 CREATE TEMP TABLE users(id bigint PRIMARY KEY, username text);
 INSERT INTO users VALUES (1,'reader');
 CREATE TEMP TABLE posts(id bigserial PRIMARY KEY, user_id bigint REFERENCES users(id), body text, created_at timestamptz DEFAULT now());
 CREATE TEMP TABLE likes(user_id bigint REFERENCES users(id), post_id bigint REFERENCES posts(id), PRIMARY KEY(user_id,post_id));`)
	if err != nil {
		t.Fatal(err)
	}
	auth := feedTestToken(t, jwt.MapClaims{"sub": "1", "username": "reader", "exp": time.Now().Add(time.Hour).Unix()})
	for _, tc := range []struct {
		method, path  string
		route, status int
		contains      string
	}{
		{"GET", "/health", feedHealth, 200, `"db":"ok"`},
		{"GET", "/feed", feedList, 200, `{"posts":[]}`},
		{"GET", "/posts/1", feedRead, 404, `"post not found"`},
		{"POST", "/posts/1/like", feedLike, 404, `"post not found"`},
		{"POST", "/posts", feedCreate, 201, `"id":1,"body":"hello"`},
		{"POST", "/posts/1/like", feedLike, 201, `"already_liked":false`},
		{"POST", "/posts/1/like", feedLike, 200, `"already_liked":true`},
		{"GET", "/posts/1", feedRead, 200, `"author":"reader","like_count":1`},
		{"GET", "/feed", feedList, 200, `"author":"reader","like_count":1`},
	} {
		r := httptest.NewRequest(tc.method, tc.path, strings.NewReader(`{"body":" hello "}`))
		r.Header.Set("Authorization", auth)
		code, b := feed(ctx, pool, r, tc.route, true)
		if code != tc.status || !strings.Contains(string(b), tc.contains) {
			t.Fatalf("%s %s: %d %s", tc.method, tc.path, code, b)
		}
	}
}
