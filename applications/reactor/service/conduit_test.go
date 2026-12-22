package main

import (
	"context"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

func TestConduitDispatchBeforeDatabase(t *testing.T) {
	t.Setenv("JWT_SECRET", "local-test")
	raw, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.MapClaims{"sub": "42", "exp": time.Now().Unix() + 60}).SignedString([]byte("local-test"))
	if err != nil {
		t.Fatal(err)
	}
	if conduitSubject(raw, []byte("local-test")) != 42 {
		t.Fatal("valid token rejected")
	}
	for _, tc := range []struct {
		name  string
		route int
		auth  string
		body  string
		valid bool
		want  int
	}{
		{"empty email update", 14, "Token " + raw, `{"user":{"email":""}}`, true, 422},
		{"unknown path", 0, "", "", false, 404},
		{"protected before body", 14, "", "", false, 401},
		{"authenticated invalid body", 14, "Token " + raw, "", false, 422},
		{"optional auth invalid", 15, "Bearer " + raw, "", false, 401},
		{"article creation requires user", 21, "", "", false, 401},
		{"comment creation validates body", 27, "Token " + raw, "", false, 422},
		{"registration requires wrapper", 11, "", `{}`, true, 422},
		{"login requires password", 12, "", `{"user":{"email":"abc"}}`, true, 422},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest("POST", "/", strings.NewReader(tc.body))
			if tc.auth != "" {
				req.Header.Set("Authorization", tc.auth)
			}
			status, _ := conduit(context.Background(), nil, req, tc.route, tc.valid)
			if status != tc.want {
				t.Fatalf("status %d, want %d", status, tc.want)
			}
		})
	}
}
