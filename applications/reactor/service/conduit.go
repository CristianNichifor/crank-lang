package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"golang.org/x/crypto/bcrypt"
)

func reply(status int, v any) (int, []byte) {
	if status == http.StatusNoContent {
		return status, nil
	}
	body, err := json.Marshal(v)
	if err != nil {
		return problem(500)
	}
	return status, body
}

func problem(status int) (int, []byte) {
	return reply(status, map[string]any{"errors": map[string][]string{"body": {http.StatusText(status)}}})
}

func conduitSubject(raw string, secret []byte) int64 {
	if len(secret) == 0 {
		return 0
	}
	claims := new(jwt.RegisteredClaims)
	token, err := jwt.ParseWithClaims(raw, claims, func(*jwt.Token) (any, error) { return secret, nil },
		jwt.WithValidMethods([]string{"HS256"}), jwt.WithExpirationRequired())
	if err != nil || !token.Valid {
		return 0
	}
	id, err := strconv.ParseUint(claims.Subject, 10, 63)
	if err != nil {
		return 0
	}
	return int64(id)
}

// Route numbers are provided by reactor_route in worker.crk.
// Authenticate before validating a protected request's JSON.
func conduit(ctx context.Context, pool *pgxpool.Pool, r *http.Request, route int, validJSON bool) (int, []byte) {
	if route < 11 || route > 29 {
		return problem(404)
	}
	secret := []byte(os.Getenv("JWT_SECRET"))
	var viewer int64
	var raw string
	switch route {
	case 11, 12, 29: // registration, login and tag listing ignore credentials.
	default:
		optional := route == 15 || route == 18 || route == 20 || route == 26
		headers := r.Header.Values("Authorization")
		if optional && len(headers) == 0 {
			break
		}
		if len(headers) != 1 || !strings.HasPrefix(headers[0], "Token ") {
			return problem(401)
		}
		raw = strings.TrimPrefix(headers[0], "Token ")
		viewer = conduitSubject(raw, secret)
		if viewer == 0 {
			return problem(401)
		}
	}
	switch route {
	case 11, 12, 14, 21, 22, 27:
		if !validJSON {
			return problem(422)
		}
	}
	switch {
	case route <= 14:
		return conduitUser(ctx, pool, r, route, viewer, raw, secret)
	case route <= 17:
		return conduitProfile(ctx, pool, r, route, viewer)
	case route <= 25:
		return articles(ctx, pool, r, route, viewer)
	default:
		return comments(ctx, pool, r, route, viewer)
	}
}

type userInput struct {
	Username, Email, Password, Bio, Image *string
}

func conduitUser(ctx context.Context, pool *pgxpool.Pool, r *http.Request, route int, id int64, raw string, secret []byte) (int, []byte) {
	var input struct{ User *userInput }
	if route != 13 {
		if json.NewDecoder(r.Body).Decode(&input) != nil || input.User == nil {
			return problem(422)
		}
	}
	u := input.User
	if route == 14 {
		for _, field := range []*string{u.Email, u.Username, u.Password} {
			if field != nil && *field == "" {
				return problem(422)
			}
		}
	}
	if route == 11 || route == 12 {
		if u.Email == nil || *u.Email == "" || u.Password == nil || *u.Password == "" {
			return problem(422)
		}
		if route == 11 && (u.Username == nil || *u.Username == "") {
			return problem(422)
		}
		if len(secret) == 0 {
			return problem(500)
		}
	}
	var hash *string
	if (route == 11 || route == 14) && u.Password != nil {
		b, err := bcrypt.GenerateFromPassword([]byte(*u.Password), 10)
		if err != nil {
			return problem(422)
		}
		encoded := string(b)
		hash = &encoded
	}
	var username, email string
	var bio, image *string
	var err error
	status := 200
	switch route {
	case 11:
		status = 201
		err = pool.QueryRow(ctx, `INSERT INTO users (username,email,password_hash) VALUES ($1,$2,$3)
            RETURNING id,username,email,bio,image`, u.Username, u.Email, hash).Scan(&id, &username, &email, &bio, &image)
	case 12:
		var stored string
		err = pool.QueryRow(ctx, `SELECT id,username,email,bio,image,password_hash FROM users WHERE email=$1`,
			u.Email).Scan(&id, &username, &email, &bio, &image, &stored)
		if err == nil && (len(*u.Password) > 72 || bcrypt.CompareHashAndPassword([]byte(stored), []byte(*u.Password)) != nil) {
			return problem(401)
		}
	case 13:
		err = pool.QueryRow(ctx, `SELECT id,username,email,bio,image FROM users WHERE id=$1`, id).Scan(&id, &username, &email, &bio, &image)
	case 14:
		err = pool.QueryRow(ctx, `UPDATE users SET email=COALESCE($2,email),username=COALESCE($3,username),
            password_hash=COALESCE($4,password_hash),bio=COALESCE($5,bio),image=COALESCE($6,image)
            WHERE id=$1 RETURNING id,username,email,bio,image`, id, u.Email, u.Username, hash, u.Bio, u.Image).Scan(&id, &username, &email, &bio, &image)
	}
	if err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return problem(401)
		}
		var dbErr *pgconn.PgError
		if errors.As(err, &dbErr) && dbErr.Code == "23505" {
			return problem(422)
		}
		return problem(500)
	}
	if route == 11 || route == 12 {
		now := time.Now().Unix()
		claims := jwt.MapClaims{"sub": strconv.FormatInt(id, 10), "iat": now, "exp": now + 30*86400}
		raw, err = jwt.NewWithClaims(jwt.SigningMethodHS256, claims).SignedString(secret)
		if err != nil {
			return problem(500)
		}
	}
	return reply(status, map[string]any{"user": map[string]any{"username": username, "email": email, "bio": bio, "image": image, "token": raw}})
}

func conduitProfile(ctx context.Context, pool *pgxpool.Pool, r *http.Request, route int, viewer int64) (int, []byte) {
	name := strings.TrimPrefix(r.URL.Path, "/api/profiles/")
	var id int64
	var username string
	var bio, image *string
	var following bool
	var err error
	if route == 15 {
		err = pool.QueryRow(ctx, `SELECT u.id,u.username,u.bio,u.image,
            EXISTS (SELECT 1 FROM follows fo WHERE fo.follower_id=$1 AND fo.followee_id=u.id)
            FROM users u WHERE u.username=$2`, viewer, name).Scan(&id, &username, &bio, &image, &following)
	} else {
		err = pool.QueryRow(ctx, `SELECT id,username,bio,image FROM users WHERE username=$1`,
			strings.TrimSuffix(name, "/follow")).Scan(&id, &username, &bio, &image)
		if err == nil {
			following = route == 16
			if following {
				_, err = pool.Exec(ctx, `INSERT INTO follows (follower_id,followee_id) VALUES ($1,$2) ON CONFLICT DO NOTHING`, viewer, id)
			} else {
				_, err = pool.Exec(ctx, `DELETE FROM follows WHERE follower_id=$1 AND followee_id=$2`, viewer, id)
			}
		}
	}
	if errors.Is(err, pgx.ErrNoRows) {
		return problem(404)
	}
	if err != nil {
		return problem(500)
	}
	return reply(200, map[string]any{"profile": map[string]any{"username": username, "bio": bio, "image": image, "following": following}})
}
