package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type conduitComment struct {
	ID      int64  `json:"id"`
	Body    string `json:"body"`
	Created string `json:"createdAt"`
	Updated string `json:"updatedAt"`
	Author  struct {
		Username  string  `json:"username"`
		Bio       *string `json:"bio"`
		Image     *string `json:"image"`
		Following bool    `json:"following"`
	} `json:"author"`
}

func scanComment(row pgx.Row) (conduitComment, error) {
	var c conduitComment
	var created, updated time.Time
	err := row.Scan(&c.ID, &c.Body, &created, &updated, &c.Author.Username,
		&c.Author.Bio, &c.Author.Image, &c.Author.Following)
	if err != nil {
		return c, err
	}
	const millis = "2006-01-02T15:04:05.000Z"
	c.Created = created.UTC().Format(millis)
	c.Updated = updated.UTC().Format(millis)
	return c, nil
}

func comments(ctx context.Context, pool *pgxpool.Pool, r *http.Request, route int, viewer int64) (int, []byte) {
	if route == 29 {
		rows, err := pool.Query(ctx, "SELECT name FROM tags ORDER BY name")
		if err != nil {
			return problem(500)
		}
		tags, err := pgx.CollectRows(rows, pgx.RowTo[string])
		if err != nil {
			return problem(500)
		}
		return reply(200, map[string][]string{"tags": tags})
	}

	parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/api/articles/"), "/")
	if len(parts) < 2 || parts[0] == "" || parts[1] != "comments" {
		return problem(404)
	}
	slug := parts[0]
	if route == 28 {
		if len(parts) != 3 {
			return problem(404)
		}
		id, err := strconv.ParseInt(parts[2], 10, 64)
		if err != nil {
			return problem(404)
		}
		var owner int64
		err = pool.QueryRow(ctx, `SELECT c.author_id FROM comments c
            JOIN articles a ON a.id = c.article_id WHERE c.id = $1 AND a.slug = $2`, id, slug).Scan(&owner)
		if errors.Is(err, pgx.ErrNoRows) {
			return problem(404)
		}
		if err != nil {
			return problem(500)
		}
		if viewer != owner {
			return problem(403)
		}
		result, err := pool.Exec(ctx, "DELETE FROM comments WHERE id = $1 AND author_id = $2", id, viewer)
		if err != nil {
			return problem(500)
		}
		if result.RowsAffected() == 0 {
			return problem(404)
		}
		return 204, nil
	}
	if len(parts) != 2 || (route != 26 && route != 27) {
		return problem(404)
	}

	// Validate before the lookup, including when the article is missing.
	var input struct {
		Comment struct {
			Body string `json:"body"`
		} `json:"comment"`
	}
	if route == 27 {
		if json.NewDecoder(r.Body).Decode(&input) != nil || input.Comment.Body == "" {
			return problem(422)
		}
	}
	var article int64
	err := pool.QueryRow(ctx, "SELECT id FROM articles WHERE slug = $1", slug).Scan(&article)
	if errors.Is(err, pgx.ErrNoRows) {
		return problem(404)
	}
	if err != nil {
		return problem(500)
	}

	if route == 27 {
		c, err := scanComment(pool.QueryRow(ctx, `WITH c AS (
              INSERT INTO comments (article_id, author_id, body) VALUES ($1, $2, $3)
              RETURNING id, body, created_at, updated_at, author_id)
            SELECT c.id, c.body, c.created_at, c.updated_at, u.username, u.bio, u.image, false
            FROM c JOIN users u ON u.id = c.author_id`, article, viewer, input.Comment.Body))
		if err != nil {
			return problem(500)
		}
		return reply(201, map[string]conduitComment{"comment": c})
	}

	rows, err := pool.Query(ctx, `SELECT c.id, c.body, c.created_at, c.updated_at, u.username, u.bio, u.image,
        EXISTS (SELECT 1 FROM follows WHERE follower_id = $1 AND followee_id = c.author_id)
        FROM comments c JOIN users u ON u.id = c.author_id
        WHERE c.article_id = $2 ORDER BY c.created_at DESC, c.id DESC LIMIT 100`, viewer, article)
	if err != nil {
		return problem(500)
	}
	list, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (conduitComment, error) {
		return scanComment(row)
	})
	if err != nil {
		return problem(500)
	}
	return reply(200, map[string][]conduitComment{"comments": list})
}
