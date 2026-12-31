package main

import (
	"bytes"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"strings"
	"testing"
	"time"

	"github.com/corazawaf/coraza-coreruleset/v4"
	"github.com/corazawaf/coraza/v3"
)

func synthetic(path, body string) *http.Request {
	method := "GET"
	if body != "" {
		method = "POST"
	}
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Host = host
	r.RemoteAddr = "127.0.0.1:8080"
	r.Header.Set("X-Portal-Client", "192.0.2.1")
	r.Header.Set("User-Agent", "Portal Integration")
	r.Header.Set("Accept", "application/json, text/event-stream")
	if body != "" {
		kind := "application/json"
		if !strings.HasPrefix(body, "{") {
			kind = "application/x-www-form-urlencoded"
		}
		r.Header.Set("Content-Type", kind)
	}
	return r
}
func run(e *edge, r *http.Request) *httptest.ResponseRecorder {
	out := httptest.NewRecorder()
	e.ServeHTTP(out, r)
	return out
}
func fixture(t *testing.T) *edge {
	t.Helper()
	waf, err := newInspector()
	if err != nil {
		t.Fatal(err)
	}
	return &edge{peer: netip.MustParseAddr("127.0.0.1"), blocking: true, waf: waf, upstream: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) })}
}
func TestAccepted(t *testing.T) {
	e := fixture(t)
	for _, sample := range [][2]string{
		{"/", ""}, {"/healthz", ""}, {"/.well-known/oauth-protected-resource/mcp", ""},
		{"/auth/request", "email=owner%40example.org"}, {"/oauth/token", "grant_type=authorization_code&code=sample"},
		{"/settings?tab=calculator&view=export", ""},
		{"/settings?tab=calculator&view=card", "name=%D0%91%D1%83%D1%82%D0%BE%D0%BD&weight=11.2"},
		{"/api/read", "{\"operation\":\"ozon_products\",\"arguments\":{}}"},
		{"/mcp", "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"ozon_reviews\",\"arguments\":{\"query\":\"Лампа\"}}}"},
		{"/mcp", "{\"file\":\"" + strings.Repeat("a", 180000) + "\"}"},
	} {
		r := synthetic(sample[0], sample[1])
		if got := run(e, r).Code; got != 204 {
			t.Errorf("%s returned %d", sample[0], got)
		}
	}
}
func TestLargeBodyBudget(t *testing.T) {
	e := fixture(t)
	e.large.Store(2)
	for _, length := range []int64{-1, 262145} {
		r := synthetic("/mcp", "{}")
		r.ContentLength = length
		if out := run(e, r); out.Code != 429 || out.Header().Get("Retry-After") == "" || e.large.Load() != 2 {
			t.Fatal("heavy request admitted or leaked capacity")
		}
	}
	if run(e, synthetic("/mcp", "{}")).Code != 204 {
		t.Fatal("small request blocked")
	}
	e.large.Store(0)
	r := synthetic("/mcp", "{}")
	r.ContentLength = -1
	if run(e, r).Code != 204 || e.large.Load() != 0 {
		t.Fatal("body capacity not released")
	}
}
func TestBoundaries(t *testing.T) {
	e := fixture(t)
	for _, path := range []string{"/api/content-factory/analytics/accounts", "/internal/content-factory/catalog/refresh", "/private.txt", "/.env", "/settings/debug.json", "/settings//check", "/api/metrics"} {
		if run(e, synthetic(path, "")).Code != 404 {
			t.Fatal(path)
		}
	}
	r := synthetic("/mcp", "{}")
	r.RemoteAddr = "192.0.2.2:1234"
	if run(e, r).Code != 403 {
		t.Fatal("untrusted peer")
	}
	r = synthetic("/mcp", "{}")
	r.Host = "example.org"
	if run(e, r).Code != 403 {
		t.Fatal("unknown host")
	}
	r = synthetic("/mcp", "{}")
	r.Header.Add("X-Portal-Client", "192.0.2.3")
	if run(e, r).Code != 403 {
		t.Fatal("ambiguous address")
	}
	r = synthetic("/settings", "x=a")
	r.ContentLength = 262145
	if run(e, r).Code != 413 {
		t.Fatal("body limit")
	}
	e.waf = nil
	if run(e, synthetic("/mcp", "{}")).Code != 503 {
		t.Fatal("inspection must fail closed")
	}
}
func TestSyntheticRuleAndRedaction(t *testing.T) {
	e := fixture(t)
	waf, err := coraza.NewWAF(coraza.NewWAFConfig().WithRootFS(coreruleset.FS).WithDirectives(directives +
		"\nSecRule ARGS:json.fixture \"@streq PORTAL_TEST\" \"id:10003,phase:2,deny,status:403,nolog\"\n"))
	if err != nil {
		t.Fatal(err)
	}
	e.waf = waf
	var logs bytes.Buffer
	old := log.Writer()
	defer log.SetOutput(old)
	log.SetOutput(&logs)
	r := func() *http.Request {
		req := synthetic("/mcp", "{\"fixture\":\"PORTAL_TEST\",\"other\":\"sample-private\"}")
		req.Header.Set("Authorization", "Bearer sample-private")
		return req
	}
	e.blocking = false
	if run(e, r()).Code != 204 || !strings.Contains(logs.String(), "matched=true") {
		t.Fatal("observation missing", logs.String())
	}
	e.blocking = true
	if out := run(e, r()); out.Code != 403 || !strings.HasPrefix(out.Header().Get("Content-Type"), "application/json") {
		t.Fatal("blocking missing")
	}
	if strings.Contains(logs.String(), "sample-private") || strings.Contains(logs.String(), "PORTAL_TEST") {
		t.Fatal("leak")
	}
}
func TestSuspensionAndExpiry(t *testing.T) {
	e := fixture(t)
	for range 8 {
		if run(e, synthetic("/unknown", "")).Code != 404 {
			t.Fatal("unexpected response")
		}
	}
	if out := run(e, synthetic("/", "")); out.Code != 429 || out.Header().Get("Retry-After") == "" {
		t.Fatal("missing temporary ban")
	}
	ip := netip.MustParseAddr("192.0.2.1")
	now := time.Now().Add(121 * time.Second)
	for range 8 {
		fn, _, _ := e.guard.acquire(ip, "file", now)
		if fn == nil {
			t.Fatal("did not expire")
		}
		fn(false)
	}
	if fn, _, _ := e.guard.acquire(ip, "file", now); fn != nil {
		t.Fatal("file quota")
	}
	fn, _, _ := e.guard.acquire(ip, "mcp", now)
	if fn == nil {
		t.Fatal("profiles not separated")
	}
	fn(false)
}
func TestOrdinaryMissingPagesDoNotSuspendMCP(t *testing.T) {
	e := fixture(t)
	e.upstream = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(404) })
	for range 10 {
		for _, p := range []string{"/favicon.ico", "/robots.txt", "/settings/missing"} {
			if run(e, synthetic(p, "")).Code != 404 {
				t.Fatal("normal request blocked")
			}
		}
	}
	e.blocking = false
	for range 8 {
		run(e, synthetic("/unknown", ""))
	}
	if run(e, synthetic("/mcp", "{}")).Code != 429 {
		t.Fatal("scanner was not suspended in observation")
	}
	other := synthetic("/mcp", "{}")
	other.Header.Set("X-Portal-Client", "192.0.2.22")
	if run(e, other).Code != 404 {
		t.Fatal("unrelated client blocked")
	}
}
func TestHTTPProxy(t *testing.T) {
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if r.Host != host || r.Header.Get("X-Portal-Client") != "192.0.2.1" || r.Header.Get("X-Forwarded-For") != "" || r.Header.Get("Authorization") != "Bearer fixture" || string(raw) != "{\"id\":9}" {
			t.Error("wrong request")
		}
		w.Header().Set("WWW-Authenticate", "Bearer")
		w.WriteHeader(401)
	}))
	e := fixture(t)
	e.upstream = backend(netip.MustParseAddrPort(app.Listener.Addr().String()))
	r := synthetic("/mcp", "{\"id\":9}")
	r.Header.Set("X-Forwarded-For", "192.0.2.8")
	r.Header.Set("Authorization", "Bearer fixture")
	out := run(e, r)
	if out.Code != 401 || out.Header().Get("WWW-Authenticate") != "Bearer" || out.Header().Get("Cache-Control") != "no-store" {
		t.Error("protocol lost")
	}
	app.Close()
	if run(e, synthetic("/", "")).Code != 503 {
		t.Fatal("unexpected fallback")
	}
}
