package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/golang-jwt/jwt/v5"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Keep in sync with reactor_route in worker.crk.
const (
	feedHealth = 1
	feedList   = 2
	feedRead   = 3
	feedCreate = 4
	feedLike   = 5
)

var feedStart = time.Now()

type feedPost struct {
	ID        int64  `json:"id"`
	Body      string `json:"body"`
	CreatedAt string `json:"created_at"`
	Author    string `json:"author"`
	LikeCount int    `json:"like_count"`
}

const feedSelect = `SELECT p.id, p.body, p.created_at, u.username,
       (SELECT count(*) FROM likes l WHERE l.post_id = p.id)::int AS like_count
  FROM posts p JOIN users u ON u.id = p.user_id `

func feedTimestamp(t time.Time) string {
	return t.UTC().Format("2006-01-02T15:04:05.000Z")
}

func scanPost(row pgx.Row) (feedPost, error) {
	var p feedPost
	var t time.Time
	err := row.Scan(&p.ID, &p.Body, &t, &p.Author, &p.LikeCount)
	p.CreatedAt = feedTimestamp(t)
	return p, err
}

func feedID(raw string) int64 {
	n, err := strconv.ParseUint(raw, 10, 63)
	if err != nil {
		return 0
	}
	return int64(n)
}

func feedAuth(header string) (int64, string, string) {
	raw, ok := strings.CutPrefix(header, "Bearer ")
	if !ok {
		return 0, "", "missing bearer token"
	}
	secret := os.Getenv("JWT_SECRET")
	if secret == "" {
		return 0, "", "invalid or expired token"
	}
	token, err := jwt.Parse(raw, func(*jwt.Token) (any, error) {
		return []byte(secret), nil
	}, jwt.WithValidMethods([]string{"HS256"}), jwt.WithExpirationRequired())
	if err != nil || !token.Valid {
		return 0, "", "invalid or expired token"
	}
	claims := token.Claims.(jwt.MapClaims)
	sub, _ := claims["sub"].(string)
	author, ok := claims["username"].(string)
	uid := feedID(sub)
	if uid == 0 || !ok {
		return 0, "", "invalid token payload"
	}
	return uid, author, ""
}

func feedBody(r *http.Request, validJSON bool) (string, string) {
	if !validJSON {
		return "", "malformed JSON body"
	}
	var fields map[string]json.RawMessage
	var body string
	// Crank checked JSON syntax. Non-object values also lack a body field.
	if json.NewDecoder(r.Body).Decode(&fields) != nil || json.Unmarshal(fields["body"], &body) != nil {
		return "", "body is required"
	}
	body = strings.TrimSpace(body)
	if body == "" {
		return "", "body is required"
	}
	if utf8.RuneCountInString(body) > 500 {
		return "", "body must be at most 500 characters"
	}
	return body, ""
}

func feedJSON(status int, v any) (int, []byte) {
	b, err := json.Marshal(v)
	if err != nil {
		return 500, []byte(`{"error":"internal server error"}`)
	}
	return status, b
}

func feedError(status int, message string) (int, []byte) {
	return feedJSON(status, map[string]string{"error": message})
}

// The Crank worker handles routing and JSON syntax. Use a single database
// statement per operation and wait for its result before replying.
func feed(ctx context.Context, pool *pgxpool.Pool, r *http.Request, route int, validJSON bool) (int, []byte) {
	var uid, id int64
	var author, problem string
	if route == feedCreate || route == feedLike {
		uid, author, problem = feedAuth(r.Header.Get("Authorization"))
		if problem != "" {
			return feedError(401, problem)
		}
	}
	if route == feedRead || route == feedLike {
		segment := strings.TrimPrefix(r.URL.Path, "/posts/")
		if route == feedLike {
			segment = strings.TrimSuffix(segment, "/like")
		}
		id = feedID(segment)
		if id == 0 {
			return feedError(400, "invalid post id")
		}
	}
	switch route {
	case feedHealth:
		if _, err := pool.Exec(ctx, "SELECT 1"); err != nil {
			return 503, []byte(`{"status":"degraded","db":"unreachable","error":"database unavailable"}`)
		}
		return 200, fmt.Appendf(nil, `{"status":"ok","db":"ok","uptime_s":%d}`, int64(time.Since(feedStart)/time.Second))
	case feedList:
		rows, err := pool.Query(ctx, feedSelect+"ORDER BY p.created_at DESC, p.id DESC LIMIT 20")
		if err != nil {
			break
		}
		defer rows.Close()
		posts := make([]feedPost, 0, 20)
		for rows.Next() {
			p, err := scanPost(rows)
			if err != nil {
				return feedError(500, "internal server error")
			}
			posts = append(posts, p)
		}
		if rows.Err() != nil {
			break
		}
		return feedJSON(200, map[string][]feedPost{"posts": posts})
	case feedRead:
		p, err := scanPost(pool.QueryRow(ctx, feedSelect+"WHERE p.id = $1", id))
		if errors.Is(err, pgx.ErrNoRows) {
			return feedError(404, "post not found")
		}
		if err != nil {
			break
		}
		return feedJSON(200, map[string]feedPost{"post": p})
	case feedCreate:
		body, problem := feedBody(r, validJSON)
		if problem != "" {
			return feedError(400, problem)
		}
		p := feedPost{Author: author, Body: body}
		var t time.Time
		err := pool.QueryRow(ctx, "INSERT INTO posts (user_id, body) VALUES ($1, $2) RETURNING id, created_at", uid, body).Scan(&p.ID, &t)
		if err != nil {
			break
		}
		p.CreatedAt = feedTimestamp(t)
		return feedJSON(201, map[string]feedPost{"post": p})
	case feedLike:
		tag, err := pool.Exec(ctx, "INSERT INTO likes (user_id, post_id) VALUES ($1, $2) ON CONFLICT (user_id, post_id) DO NOTHING", uid, id)
		var pgerr *pgconn.PgError
		if errors.As(err, &pgerr) && pgerr.Code == "23503" {
			return feedError(404, "post not found")
		}
		if err != nil {
			break
		}
		already := tag.RowsAffected() == 0
		status := 201
		if already {
			status = 200
		}
		return status, fmt.Appendf(nil, `{"liked":true,"already_liked":%t,"post_id":%d}`, already, id)
	default:
		return feedError(404, "not found")
	}
	return feedError(500, "internal server error")
}
