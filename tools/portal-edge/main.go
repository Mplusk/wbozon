// portal-edge is a dedicated HTTP hop between Caddy and the local portal.
// It does not own TLS or listen on a public interface.
package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"net/url"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/corazawaf/coraza/v3"
)

const host = "3dprinta.shop"

type edge struct {
	peer     netip.Addr
	blocking bool
	waf      coraza.WAF
	upstream http.Handler
	guard    guard
	large    atomic.Int32
}

func reject(w http.ResponseWriter, status int) {
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	fmt.Fprintf(w, "{\"error\":%q}", http.StatusText(status))
}

type receipt struct {
	http.ResponseWriter
	status int
}

func (r *receipt) WriteHeader(s int)           { r.status = s; r.ResponseWriter.WriteHeader(s) }
func (r *receipt) Unwrap() http.ResponseWriter { return r.ResponseWriter }

func (e *edge) ServeHTTP(writer http.ResponseWriter, r *http.Request) {
	w := &receipt{writer, 200}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	remote, err := netip.ParseAddrPort(r.RemoteAddr)
	if err != nil || remote.Addr().Unmap() != e.peer || r.Host != host || r.URL.IsAbs() ||
		len(r.Header.Values("X-Portal-Client")) != 1 {
		reject(w, 403)
		return
	}
	ip, err := netip.ParseAddr(r.Header.Get("X-Portal-Client"))
	if err != nil || ip.Zone() != "" || ip.IsUnspecified() {
		reject(w, 400)
		return
	}
	ip = ip.Unmap()
	now := time.Now()
	id := make([]byte, 16)
	rand.Read(id)
	rid := hex.EncodeToString(id)
	w.Header().Set("X-Request-Id", rid)
	name := profile(r)
	blocked, rule, failed := false, 0, false
	defer func() {
		log.Printf("event=portal_edge request_id=%s profile=%q status=%d matched=%t rule=%d failure=%t ms=%d", rid, name, w.status, blocked, rule, failed, time.Since(now).Milliseconds())
	}()
	release, delay := e.guard.acquire(ip, name, now)
	if release == nil {
		w.Header().Set("Retry-After", strconv.Itoa(int((delay+time.Second-1)/time.Second)))
		reject(w, 429)
		return
	}
	defer func() { release(e.blocking && (name == "" || blocked)) }()
	if r.URL.Path == "/favicon.ico" || r.URL.Path == "/robots.txt" {
		reject(w, 404)
		return
	}
	if name == "" {
		reject(w, 404)
		return
	}
	if r.Method != "GET" && r.Method != "POST" && r.Method != "HEAD" {
		reject(w, 405)
		return
	}
	for _, k := range []string{"Authorization", "Cookie", "Origin", "Content-Type", "Mcp-Protocol-Version", "Mcp-Name", "Mcp-Method"} {
		if len(r.Header.Values(k)) > 1 {
			reject(w, 400)
			return
		}
	}
	if r.Header.Get("Content-Encoding") != "" || r.Header.Get("Upgrade") != "" {
		reject(w, 415)
		return
	}
	if len(r.RequestURI) > 8192 || len(r.Header) > 64 {
		reject(w, 431)
		return
	}
	limit := int64(262144)
	if name == "mcp" {
		limit = 4194304
	}
	if name == "file" && r.URL.Query().Get("view") == "import" {
		limit = 1 << 20
	}
	if r.Method != "POST" {
		limit = 0
	}
	if r.ContentLength > limit {
		reject(w, 413)
		return
	}
	// Bound simultaneous buffers and parser state, even for chunked bodies.
	if limit > 262144 && (r.ContentLength < 0 || r.ContentLength > 262144) {
		n := e.large.Add(1)
		defer e.large.Add(-1)
		if n > 2 {
			w.Header().Set("Retry-After", "1")
			reject(w, 429)
			return
		}
	}
	data, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if err != nil {
		reject(w, 400)
		return
	}
	if int64(len(data)) > limit {
		reject(w, 413)
		return
	}
	r.Body = io.NopCloser(bytes.NewReader(data))
	r.ContentLength = int64(len(data))
	r.TransferEncoding = nil
	for k := range r.Header {
		if strings.Contains(k, "_") {
			reject(w, 400)
			return
		}
	}
	for _, k := range []string{"Forwarded", "X-Real-IP", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Portal-Client", "X-Request-Id"} {
		r.Header.Del(k)
	}
	blocked, rule, failed = inspect(e.waf, r, ip, data)
	if failed {
		reject(w, 503)
		return
	}
	if blocked && e.blocking {
		reject(w, 403)
		return
	}
	r.Header.Set("X-Portal-Client", ip.String())
	r.Header.Set("X-Request-Id", rid)
	e.upstream.ServeHTTP(w, r)
}

func backend(addr netip.AddrPort) *httputil.ReverseProxy {
	base := &url.URL{Scheme: "http", Host: addr.String()}
	return &httputil.ReverseProxy{
		Rewrite: func(p *httputil.ProxyRequest) {
			p.SetURL(base)
			p.Out.Host = host
			p.Out.Header.Set("X-Forwarded-Proto", "https")
			p.Out.Header.Set("X-Portal-Client", p.In.Header.Get("X-Portal-Client"))
			p.Out.Header.Set("X-Request-Id", p.In.Header.Get("X-Request-Id"))
		},
		Transport:    &http.Transport{ResponseHeaderTimeout: 100 * time.Second, IdleConnTimeout: 30 * time.Second, MaxConnsPerHost: 32, DisableCompression: true},
		ErrorLog:     log.New(io.Discard, "", 0),
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) { reject(w, 503) },
		ModifyResponse: func(res *http.Response) error {
			if res.Header.Get("Referrer-Policy") == "" {
				res.Header.Set("Referrer-Policy", "strict-origin")
			}
			for _, k := range []string{"X-Request-Id", "Cache-Control", "X-Content-Type-Options"} {
				res.Header.Del(k)
			}
			return nil
		},
	}
}

func private(ip netip.Addr) bool {
	return ip.IsValid() && ip.Zone() == "" && (ip.IsPrivate() || ip.IsLoopback())
}
func main() {
	listen, a := netip.ParseAddrPort(os.Getenv("EDGE_LISTEN"))
	peer, b := netip.ParseAddr(os.Getenv("EDGE_CADDY"))
	target, c := netip.ParseAddrPort(os.Getenv("EDGE_BACKEND"))
	mode := strings.TrimSpace(os.Getenv("EDGE_MODE"))
	if a != nil || b != nil || c != nil || !private(listen.Addr()) || !private(peer) || !target.Addr().IsLoopback() || target == listen || target.Port() == 0 || listen.Port() < 1024 || (mode != "observe" && mode != "block") {
		log.Fatal("invalid edge configuration")
	}
	waf, err := newInspector()
	if err != nil {
		log.Fatal("cannot load embedded WAF")
	}
	s := http.Server{Addr: listen.String(), Handler: &edge{peer: peer.Unmap(), blocking: mode == "block", waf: waf, upstream: backend(target)},
		ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 20 * time.Second, WriteTimeout: 115 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 32768,
		ErrorLog: log.New(io.Discard, "", 0)}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	done := make(chan struct{})
	go func() {
		<-ctx.Done()
		wait, cancel := context.WithTimeout(context.Background(), 120*time.Second)
		defer cancel()
		s.Shutdown(wait)
		close(done)
	}()
	log.Printf("portal edge ready mode=%s", mode)
	if err = s.ListenAndServe(); err != http.ErrServerClosed {
		log.Fatal("cannot start edge listener")
	}
	<-done
}
