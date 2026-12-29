package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/go-webauthn/webauthn/protocol"
)

func testGate(t *testing.T) *gate {
	t.Helper()
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	d, err := openState(dir)
	if err != nil {
		t.Fatal(err)
	}
	g, err := newGate(d)
	if err != nil {
		t.Fatal(err)
	}
	return g
}

func call(g *gate, method, path, body string, headers ...string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, "https://"+domain+path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Origin", origin)
	for i := 0; i < len(headers); i += 2 {
		if headers[i] == "Host" {
			r.Host = headers[i+1]
		} else {
			r.Header.Set(headers[i], headers[i+1])
		}
	}
	w := httptest.NewRecorder()
	g.ServeHTTP(w, r)
	return w
}
func onlyCookie(t *testing.T, w *httptest.ResponseRecorder, name string) *http.Cookie {
	t.Helper()
	for _, c := range w.Result().Cookies() {
		if c.Name == name {
			if !c.Secure || !c.HttpOnly || c.SameSite != http.SameSiteStrictMode || c.Path != "/" || c.Domain != "" || len(c.Value) != 43 || c.MaxAge <= 0 {
				t.Fatal("invalid cookie properties")
			}
			return c
		}
	}
	t.Fatal("missing cookie")
	return nil
}
func TestBoundary(t *testing.T) {
	g := testGate(t)
	for _, tc := range []struct {
		method, path string
		headers      []string
		want         int
	}{
		{"GET", "/verify", nil, 403},
		{"GET", "/_access/verify", nil, 404},
		{"GET", "/_access/owner.json", nil, 404},
		{"GET", "/_access/", []string{"Host", "other.invalid"}, 400},
		{"GET", "/_access/?invite=test", nil, 400},
		{"POST", "/_access/login/begin", []string{"Origin", ""}, 403},
		{"POST", "/_access/login/begin", []string{"Origin", "https://other.invalid"}, 403},
		{"POST", "/_access/login/begin", []string{"Content-Type", "text/plain"}, 403},
		{"POST", "/_access/register/begin", nil, 403},
		{"POST", "/_access/login/finish", nil, 409},
		{"POST", "/_access/register/finish", nil, 409},
	} {
		if w := call(g, tc.method, tc.path, "{}", tc.headers...); w.Code != tc.want {
			t.Errorf("%s %s got %d expected %d", tc.method, tc.path, w.Code, tc.want)
		}
	}
	if w := call(g, "POST", "/_access/login/begin", strings.Repeat("x", 65537)); w.Code != 413 {
		t.Fatal(w.Code)
	}
	for _, path := range []string{"/_access/", "/_access/login.js", "/_access/style.css"} {
		w := call(g, "GET", path, "")
		if w.Code != 200 || w.Body.Len() == 0 || !strings.Contains(w.Header().Get("Content-Security-Policy"), "frame-ancestors 'none'") || w.Header().Get("Cache-Control") != "no-store" {
			t.Fatal(path)
		}
	}
}
func TestWebAuthnOptionsAndFlow(t *testing.T) {
	g := testGate(t)
	if g.wa.Config.RPAllowCrossOrigin || len(g.wa.Config.RPOrigins) != 1 || g.wa.Config.RPOrigins[0] != origin {
		t.Fatal("invalid origins")
	}
	invite, err := g.dir.invite(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(g.dir.file("invite.json"))
	if err != nil || bytes.Contains(raw, []byte(invite)) {
		t.Fatal("invitation storage")
	}
	for _, kind := range []string{"register", "login"} {
		data := "{}"
		if kind == "register" {
			data = `{"token":"` + invite + `"}`
		}
		w := call(g, "POST", "/_access/"+kind+"/begin", data)
		if w.Code != 200 || strings.Contains(w.Body.String(), invite) {
			t.Fatal(kind, "begin", w.Code)
		}
		c := onlyCookie(t, w, flowCookie)
		f := g.flows[c.Value]
		if f.challenge.UserVerification != protocol.VerificationRequired || f.challenge.RelyingPartyID != domain || f.challenge.Origin != origin || !f.challenge.Expires.After(time.Now()) || len(f.challenge.Challenge) < 32 {
			t.Fatal("unsafe WebAuthn parameters")
		}
		var out struct {
			PublicKey struct {
				UserVerification       string
				AuthenticatorSelection struct{ UserVerification, ResidentKey string }
				AllowCredentials       []any
			}
		}
		if json.Unmarshal(w.Body.Bytes(), &out) != nil {
			t.Fatal("invalid options")
		}
		if kind == "register" {
			headers := []string{"Cookie", c.Name + "=" + c.Value}
			if call(g, "POST", "/_access/login/begin", "{}", headers...).Code != 409 || call(g, "POST", "/_access/login/finish", "{}", headers...).Code != 409 || len(g.flows) != 1 {
				t.Fatal("login tab suppressed registration")
			}
			if out.PublicKey.AuthenticatorSelection.ResidentKey != "required" || out.PublicKey.AuthenticatorSelection.UserVerification != "required" {
				t.Fatal("non-resident or unverified")
			}
		} else if out.PublicKey.UserVerification != "required" || len(out.PublicKey.AllowCredentials) != 0 {
			t.Fatal("login options")
		}
		w = call(g, "POST", "/_access/"+kind+"/finish", "{}", "Cookie", c.Name+"="+c.Value)
		if w.Code != 403 || len(g.flows) != 0 || len(g.sessions) != 0 {
			t.Fatal("invalid completion must consume challenge and grant no session")
		}
	}
}
func TestInviteLifecycle(t *testing.T) {
	g := testGate(t)
	now := time.Now()
	first, err := g.dir.invite(now)
	if err != nil {
		t.Fatal(err)
	}
	a := sha256.Sum256([]byte(first))
	if !g.dir.valid(a, now) || g.dir.valid(a, now.Add(inviteLife)) {
		t.Fatal("invite bounds")
	}
	second, err := g.dir.invite(now)
	if err != nil {
		t.Fatal(err)
	}
	b := sha256.Sum256([]byte(second))
	if g.dir.valid(a, now) || !g.dir.valid(b, now) {
		t.Fatal("invitation rotation")
	}
	if err = g.dir.register(a, &g.user, now); err == nil {
		t.Fatal("superseded invitation accepted")
	}
	var wg sync.WaitGroup
	wins := make(chan bool, 2)
	for range 2 {
		wg.Go(func() { wins <- g.dir.register(b, &g.user, now) == nil })
	}
	wg.Wait()
	if (<-wins) == (<-wins) || g.dir.valid(b, now) {
		t.Fatal("expected exactly one registration")
	}
}
func TestSessionLifecycle(t *testing.T) {
	g := testGate(t)
	id := token()
	headers := []string{"Cookie", sessionCookie + "=" + id}
	for _, method := range []string{"manual", "panel", "expired", "restart"} {
		g.sessions[id] = time.Now().Add(sessionLife)
		if call(g, "GET", "/verify", "", headers...).Code != 204 {
			t.Fatal("valid session refused")
		}
		switch method {
		case "manual":
			if call(g, "POST", "/_access/logout", "{}", headers...).Code != 200 {
				t.Fatal(method)
			}
		case "panel":
			if call(g, "GET", "/verify", "", append(headers, "X-Neon-Logout", "1")...).Code != 204 {
				t.Fatal(method)
			}
		case "expired":
			g.sessions[id] = time.Now().Add(-time.Second)
		case "restart":
			fresh, err := newGate(g.dir)
			if err != nil || !bytes.Equal(g.user.ID, fresh.user.ID) {
				t.Fatal("persistent identity")
			}
			g = fresh
		}
		if call(g, "GET", "/verify", "", headers...).Code != 403 {
			t.Fatalf("session survived %s", method)
		}
	}
}
func TestBoundedChallenges(t *testing.T) {
	g := testGate(t)
	for i := 0; i < maxFlows; i++ {
		g.flows[token()] = flow{expires: time.Now().Add(flowLife)}
	}
	if call(g, "POST", "/_access/login/begin", "{}").Code != 429 {
		t.Fatal("no limit")
	}
	g.prune(time.Now().Add(2 * flowLife))
	if len(g.flows) != 0 {
		t.Fatal("stale challenges")
	}
}
func TestFailClosedState(t *testing.T) {
	g := testGate(t)
	if err := os.WriteFile(g.dir.file("owner.json"), []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := newGate(g.dir); err == nil {
		t.Fatal("corrupt identity replaced")
	}
	if err := os.Chmod(string(g.dir), 0755); err != nil {
		t.Fatal(err)
	}
	if _, err := openState(string(g.dir)); err == nil {
		t.Fatal("unprotected directory")
	}
}
