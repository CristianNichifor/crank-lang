package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Only detail requests read the article body. Keep list and detail projections
// in the same column order so both use the same scanner.
const articleFields = `
 a.slug, a.title, a.description, a.created_at, a.updated_at,
 ARRAY(SELECT t.name FROM article_tags l JOIN tags t ON t.id = l.tag_id
       WHERE l.article_id = a.id ORDER BY t.name),
 (SELECT count(*) FROM favorites f WHERE f.article_id = a.id),
 EXISTS (SELECT FROM favorites f WHERE f.article_id = a.id AND f.user_id = @viewer),
 u.username, u.bio, u.image,
 EXISTS (SELECT FROM follows f WHERE f.follower_id = @viewer AND f.followee_id = a.author_id)
 FROM articles a JOIN users u ON u.id = a.author_id `

type articleView struct {
	Body        *string  `json:"body,omitempty"`
	Slug        string   `json:"slug"`
	Title       string   `json:"title"`
	Description string   `json:"description"`
	Created     string   `json:"createdAt"`
	Updated     string   `json:"updatedAt"`
	Tags        []string `json:"tagList"`
	Count       int64    `json:"favoritesCount"`
	Favorited   bool     `json:"favorited"`
	Author      struct {
		Username  string  `json:"username"`
		Bio       *string `json:"bio"`
		Image     *string `json:"image"`
		Following bool    `json:"following"`
	} `json:"author"`
}

func scanArticle(row pgx.Row) (articleView, error) {
	var a articleView
	var created, updated time.Time
	err := row.Scan(&a.Body, &a.Slug, &a.Title, &a.Description, &created, &updated,
		&a.Tags, &a.Count, &a.Favorited, &a.Author.Username, &a.Author.Bio, &a.Author.Image, &a.Author.Following)
	const milliseconds = "2006-01-02T15:04:05.000Z"
	a.Created, a.Updated = created.UTC().Format(milliseconds), updated.UTC().Format(milliseconds)
	return a, err
}

func articlePage(q url.Values, key string, fallback int64) (int64, bool) {
	if !q.Has(key) {
		return fallback, true
	}
	n, err := strconv.ParseUint(q.Get(key), 10, 63)
	return int64(n), err == nil
}

func listArticles(ctx context.Context, pool *pgxpool.Pool, q url.Values, feed bool, viewer int64) (int, []byte) {
	limit, ok := articlePage(q, "limit", 20)
	if !ok || limit < 1 || limit > 100 {
		return problem(422)
	}
	offset, ok := articlePage(q, "offset", 0)
	if !ok {
		return problem(422)
	}

	// Page only IDs before fetching article details. Reuse the same filter for
	// the independent total, capped before counting and unaffected by offset.
	ids := "SELECT id FROM articles"
	args := pgx.NamedArgs{"viewer": viewer, "limit": limit, "offset": offset}
	switch {
	case feed:
		ids = "SELECT id FROM articles WHERE author_id IN (SELECT followee_id FROM follows WHERE follower_id=@viewer)"
	case q.Get("tag") != "":
		ids = "SELECT article_id FROM article_tags WHERE tag_id=(SELECT id FROM tags WHERE name=@filter)"
		args["filter"] = q.Get("tag")
	case q.Get("author") != "":
		ids = "SELECT id FROM articles WHERE author_id=(SELECT id FROM users WHERE username=@filter)"
		args["filter"] = q.Get("author")
	case q.Get("favorited") != "":
		ids = "SELECT article_id FROM favorites WHERE user_id=(SELECT id FROM users WHERE username=@filter)"
		args["filter"] = q.Get("favorited")
	}
	page := ids + " ORDER BY 1 DESC LIMIT @limit OFFSET @offset"
	if feed {
		// Bound the sort input for accounts following prolific authors.
		page = `SELECT recent.id FROM follows f CROSS JOIN LATERAL
 (SELECT id FROM articles WHERE author_id=f.followee_id ORDER BY id DESC
 LIMIT (LEAST((@limit::bigint)::numeric + @offset::bigint,9223372036854775807)::bigint)) recent
 WHERE f.follower_id=@viewer ORDER BY recent.id DESC LIMIT @limit::bigint OFFSET @offset::bigint`
	}
	sql := "SELECT NULL::text," + articleFields + "WHERE a.id IN (" + page + ") ORDER BY a.id DESC"
	rows, err := pool.Query(ctx, sql, args)
	if err != nil {
		return problem(500)
	}
	result, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (articleView, error) { return scanArticle(row) })
	if err != nil {
		return problem(500)
	}
	if result == nil {
		result = []articleView{}
	}
	var count int
	if err := pool.QueryRow(ctx, "SELECT count(*) FROM ("+ids+" LIMIT 1000) capped", args).Scan(&count); err != nil {
		return problem(500)
	}
	return reply(200, map[string]any{"articles": result, "articlesCount": count})
}

type articleInput struct {
	Title       *string  `json:"title"`
	Description *string  `json:"description"`
	Body        *string  `json:"body"`
	Tags        []string `json:"tagList"`
}

func readArticle(r *http.Request, create bool) *articleInput {
	var envelope struct {
		Article *articleInput `json:"article"`
	}
	if json.NewDecoder(r.Body).Decode(&envelope) != nil || envelope.Article == nil {
		return nil
	}
	a := envelope.Article
	for _, s := range []*string{a.Title, a.Description, a.Body} {
		if (create && s == nil) || (s != nil && *s == "") {
			return nil
		}
	}
	for _, tag := range a.Tags {
		if tag == "" {
			return nil
		}
	}
	return a
}

const articleSlug = "trim(both '-' from lower(regexp_replace($2::text, '[^A-Za-z0-9]+', '-', 'g'))) || '-' || "

func createArticle(ctx context.Context, pool *pgxpool.Pool, viewer int64, a *articleInput) (int64, error) {
	var id int64
	err := pgx.BeginFunc(ctx, pool, func(tx pgx.Tx) error {
		err := tx.QueryRow(ctx, `INSERT INTO articles (id,slug,author_id,title,description,body)
 SELECT n.id,`+articleSlug+`n.id,$1,$2,$3,$4
 FROM (SELECT nextval(pg_get_serial_sequence('articles','id')) AS id) n RETURNING id`,
			viewer, a.Title, a.Description, a.Body).Scan(&id)
		if err != nil || len(a.Tags) == 0 {
			return err
		}
		// A deterministic insertion order avoids locking shared tags in opposite orders.
		if _, err = tx.Exec(ctx, `INSERT INTO tags(name) SELECT DISTINCT unnest($1::text[]) ORDER BY 1
 ON CONFLICT(name) DO NOTHING`, a.Tags); err != nil {
			return err
		}
		_, err = tx.Exec(ctx, `INSERT INTO article_tags(article_id,tag_id) SELECT $1,id FROM tags WHERE name=ANY($2::text[])`, id, a.Tags)
		return err
	})
	return id, err
}

func articles(ctx context.Context, pool *pgxpool.Pool, r *http.Request, route int, viewer int64) (int, []byte) {
	if route == 18 || route == 19 {
		return listArticles(ctx, pool, r.URL.Query(), route == 19, viewer)
	}
	slug, _, _ := strings.Cut(strings.TrimPrefix(r.URL.Path, "/api/articles/"), "/")
	var id int64
	var err error
	status := 200
	where := "WHERE a.id=@id"
	switch route {
	case 20:
		where = "WHERE a.slug=@slug"
	case 21:
		a := readArticle(r, true)
		if a == nil {
			return problem(422)
		}
		id, err = createArticle(ctx, pool, viewer, a)
		status = 201
	case 22, 23, 24, 25:
		var author int64
		err = pool.QueryRow(ctx, "SELECT id,author_id FROM articles WHERE slug=$1", slug).Scan(&id, &author)
		if errors.Is(err, pgx.ErrNoRows) {
			return problem(404)
		}
		if err != nil {
			return problem(500)
		}
		if (route == 22 || route == 23) && viewer != author {
			return problem(403)
		}
		switch route {
		case 22:
			a := readArticle(r, false)
			if a == nil {
				return problem(422)
			}
			_, err = pool.Exec(ctx, `UPDATE articles SET title=COALESCE($2,title),description=COALESCE($3,description),
 body=COALESCE($4,body),slug=CASE WHEN $2::text IS NULL THEN slug ELSE `+articleSlug+`id END,
 updated_at=now() WHERE id=$1`, id, a.Title, a.Description, a.Body)
		case 23:
			if _, err = pool.Exec(ctx, "DELETE FROM articles WHERE id=$1", id); err != nil {
				return problem(500)
			}
			return 204, nil
		case 24:
			_, err = pool.Exec(ctx, "INSERT INTO favorites(user_id,article_id) VALUES ($1,$2) ON CONFLICT DO NOTHING", viewer, id)
		case 25:
			_, err = pool.Exec(ctx, "DELETE FROM favorites WHERE user_id=$1 AND article_id=$2", viewer, id)
		}
	default:
		return problem(404)
	}
	if err != nil {
		return problem(500)
	}
	row := pool.QueryRow(ctx, "SELECT a.body,"+articleFields+where, pgx.NamedArgs{"viewer": viewer, "id": id, "slug": slug})
	article, err := scanArticle(row)
	if errors.Is(err, pgx.ErrNoRows) {
		return problem(404)
	}
	if err != nil {
		return problem(500)
	}
	return reply(status, map[string]articleView{"article": article})
}
