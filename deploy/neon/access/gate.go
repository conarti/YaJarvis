package main

import (
	"bytes"
	"crypto/sha256"
	"embed"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"os"
	"sync"
	"time"

	"github.com/go-webauthn/webauthn/protocol"
	"github.com/go-webauthn/webauthn/webauthn"
)

const (
	domain        = "midi.belouscloud.ru"
	origin        = "https://" + domain
	flowCookie    = "__Host-NeonFlow"
	sessionCookie = "__Host-NeonSession"
	sessionLife   = 8 * time.Hour
	flowLife      = 3 * time.Minute
	maxFlows      = 256
	maxSessions   = 32
)

//go:embed web/index.html web/login.js web/style.css
var site embed.FS

type flow struct {
	registration bool
	invite       [sha256.Size]byte
	challenge    webauthn.SessionData
	expires      time.Time
}

// A single owner, a small fixed number of credentials and ephemeral sessions.
// HTTP bodies are fully bounded and read before acquiring mu.
type gate struct {
	mu       sync.Mutex
	dir      stateDir
	user     owner
	wa       *webauthn.WebAuthn
	flows    map[string]flow
	sessions map[string]time.Time
}

func newGate(d stateDir) (*gate, error) {
	u, err := d.loadOwner()
	if errors.Is(err, os.ErrNotExist) {
		u.ID = randomBytes()
		err = d.write("owner.json", u)
	}
	if err != nil {
		return nil, err
	}
	limits := webauthn.TimeoutConfig{Enforce: true, Timeout: flowLife, TimeoutUVD: flowLife}
	wa, err := webauthn.New(&webauthn.Config{
		RPID: domain, RPDisplayName: "Миди", RPOrigins: []string{origin},
		RPTopOriginVerificationMode: protocol.TopOriginExplicitVerificationMode,
		RPAllowCrossOrigin:          false, AttestationPreference: protocol.PreferNoAttestation,
		AuthenticatorSelection: protocol.AuthenticatorSelection{UserVerification: protocol.VerificationRequired},
		Timeouts:               webauthn.TimeoutsConfig{Registration: limits, Login: limits},
	})
	if err != nil {
		return nil, err
	}
	return &gate{user: u, dir: d, wa: wa, flows: make(map[string]flow), sessions: make(map[string]time.Time)}, nil
}

func cookie(r *http.Request, name string) string {
	c, err := r.Cookie(name)
	if err != nil || len(c.Value) != 43 {
		return ""
	}
	return c.Value
}
func setCookie(w http.ResponseWriter, name, value string, ttl time.Duration) {
	http.SetCookie(w, &http.Cookie{Name: name, Value: value, Path: "/", Secure: true, HttpOnly: true, SameSite: http.SameSiteStrictMode, MaxAge: int(ttl / time.Second)})
}
func clearCookie(w http.ResponseWriter, name string) { setCookie(w, name, "", -time.Second) }
func jsonReply(w http.ResponseWriter, data any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(data)
}
func success(w http.ResponseWriter) { jsonReply(w, map[string]bool{"ok": true}) }

func asset(w http.ResponseWriter, path string) {
	var file, typ string
	switch path {
	case "/_access/":
		file, typ = "index.html", "text/html"
	case "/_access/login.js":
		file, typ = "login.js", "text/javascript"
	case "/_access/style.css":
		file, typ = "style.css", "text/css"
	default:
		w.WriteHeader(http.StatusNotFound)
		return
	}
	b, _ := site.ReadFile("web/" + file)
	w.Header().Set("Content-Type", typ+"; charset=utf-8")
	w.Write(b)
}

func (g *gate) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	h := w.Header()
	h.Set("Cache-Control", "no-store")
	h.Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("X-Frame-Options", "DENY")
	h.Set("Permissions-Policy", "publickey-credentials-create=(self), publickey-credentials-get=(self)")
	if r.Host != domain || r.URL.RawQuery != "" || r.URL.RawPath != "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	if r.Method == http.MethodGet || r.Method == http.MethodHead {
		if r.URL.Path == "/verify" && r.Method == http.MethodGet {
			g.verify(w, r)
			return
		}
		asset(w, r.URL.Path)
		return
	}
	if r.Method != http.MethodPost {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	typ, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || typ != "application/json" || len(r.Header.Values("Origin")) != 1 || r.Header.Get("Origin") != origin {
		w.WriteHeader(http.StatusForbidden)
		return
	}
	data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 64<<10))
	if err != nil {
		w.WriteHeader(http.StatusRequestEntityTooLarge)
		return
	}
	if !json.Valid(data) {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	r.Body = io.NopCloser(bytes.NewReader(data))
	g.mu.Lock()
	defer g.mu.Unlock()
	now := time.Now()
	g.prune(now)
	switch r.URL.Path {
	case "/_access/register/begin", "/_access/login/begin":
		g.begin(w, r, data, now)
	case "/_access/register/finish", "/_access/login/finish":
		g.finish(w, r, now)
	case "/_access/logout":
		delete(g.sessions, cookie(r, sessionCookie))
		delete(g.flows, cookie(r, flowCookie))
		clearCookie(w, flowCookie)
		clearCookie(w, sessionCookie)
		clearCookie(w, "jarvis_session")
		success(w)
	default:
		w.WriteHeader(http.StatusNotFound)
	}
}

func (g *gate) verify(w http.ResponseWriter, r *http.Request) {
	g.mu.Lock()
	defer g.mu.Unlock()
	id := cookie(r, sessionCookie)
	if !g.sessions[id].After(time.Now()) {
		delete(g.sessions, id)
		w.WriteHeader(http.StatusForbidden)
		return
	}
	if r.Header.Get("X-Neon-Logout") == "1" {
		delete(g.sessions, id)
	}
	w.WriteHeader(http.StatusNoContent)
}

func (g *gate) prune(now time.Time) {
	for k, v := range g.sessions {
		if !v.After(now) {
			delete(g.sessions, k)
		}
	}
	for k, v := range g.flows {
		if !v.expires.After(now) {
			delete(g.flows, k)
		}
	}
}

func (g *gate) begin(w http.ResponseWriter, r *http.Request, body []byte, now time.Time) {
	f := flow{registration: r.URL.Path == "/_access/register/begin", expires: now.Add(flowLife)}
	var options any
	var session *webauthn.SessionData
	var err error
	if f.registration {
		var in struct{ Token string }
		if json.Unmarshal(body, &in) != nil || len(in.Token) != 43 {
			w.WriteHeader(403)
			return
		}
		f.invite = sha256.Sum256([]byte(in.Token))
		if len(g.user.Keys) >= maxKeys || !g.dir.valid(f.invite, now) {
			w.WriteHeader(403)
			return
		}
	}
	// A second tab loading the login form must not silently cancel an
	// enrollment in progress in this browser.
	previous := cookie(r, flowCookie)
	if prior, ok := g.flows[previous]; ok && prior.registration && !f.registration && g.dir.valid(prior.invite, now) {
		w.WriteHeader(http.StatusConflict)
		return
	}
	delete(g.flows, previous)
	if len(g.flows) >= maxFlows {
		w.WriteHeader(http.StatusTooManyRequests)
		return
	}
	if f.registration {
		options, session, err = g.wa.BeginRegistration(&g.user,
			webauthn.WithResidentKeyRequirement(protocol.ResidentKeyRequirementRequired),
			webauthn.WithRegistrationOrigin(origin),
			webauthn.WithExclusions(webauthn.Credentials(g.user.Keys).CredentialDescriptors()),
			webauthn.WithExtensions(webauthn.WithExtensionCredProps()))
	} else {
		options, session, err = g.wa.BeginDiscoverableLogin(webauthn.WithLoginOrigin(origin), webauthn.WithUserVerification(protocol.VerificationRequired))
	}
	if err != nil {
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	f.challenge = *session
	id := token()
	g.flows[id] = f
	setCookie(w, flowCookie, id, flowLife)
	jsonReply(w, options)
}

func (g *gate) finish(w http.ResponseWriter, r *http.Request, now time.Time) {
	id := cookie(r, flowCookie)
	f, ok := g.flows[id]
	if !ok || !f.expires.After(now) || f.registration != (r.URL.Path == "/_access/register/finish") {
		w.WriteHeader(http.StatusConflict)
		return
	}
	delete(g.flows, id)
	clearCookie(w, flowCookie)
	var key *webauthn.Credential
	var err error
	if f.registration {
		if !g.dir.valid(f.invite, now) || len(g.user.Keys) >= maxKeys {
			w.WriteHeader(http.StatusGone)
			return
		}
		key, err = g.wa.FinishRegistration(&g.user, f.challenge, r)
	} else {
		_, key, err = g.wa.FinishPasskeyLogin(g.user.lookup, f.challenge, r)
	}
	if err != nil || key == nil || key.Authenticator.CloneWarning || !key.Flags.UserVerified || !key.Flags.UserPresent {
		w.WriteHeader(403)
		return
	}
	updated := g.user
	updated.Keys = append([]webauthn.Credential(nil), g.user.Keys...)
	index := updated.index(key.ID)
	if f.registration {
		if index != -1 || (key.Extensions.RK != nil && !*key.Extensions.RK) {
			w.WriteHeader(403)
			return
		}
		// The verifier only needs the public credential and its flags/counter.
		key.Attestation = webauthn.CredentialAttestation{}
		updated.Keys = append(updated.Keys, *key)
		updated.Registered = now.Unix()
		err = g.dir.register(f.invite, &updated, time.Now())
	} else {
		if index < 0 {
			w.WriteHeader(403)
			return
		}
		updated.Keys[index] = *key
		updated.LastLogin = now.Unix()
		updated.Logins++
		err = g.dir.write("owner.json", &updated)
	}
	if err != nil {
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	g.user = updated
	delete(g.sessions, cookie(r, sessionCookie))
	if len(g.sessions) >= maxSessions {
		var oldest string
		for k, expiry := range g.sessions {
			if oldest == "" || expiry.Before(g.sessions[oldest]) {
				oldest = k
			}
		}
		delete(g.sessions, oldest)
	}
	session := token()
	g.sessions[session] = now.Add(sessionLife)
	setCookie(w, sessionCookie, session, sessionLife)
	success(w)
}
