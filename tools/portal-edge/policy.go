package main

import (
	"net/http"
	"net/netip"
	"strings"
	"sync"
	"time"
)

// All paths exposed by the portal are static ASCII paths. The only variable
// parameters are in the query and body. Never expose the local worker routes.
func profile(r *http.Request) string {
	p := r.URL.Path
	if r.URL.RawPath != "" || strings.ContainsAny(p, "\\\x00") || strings.Contains(p, "//") {
		return ""
	}
	switch p {
	case "/", "/favicon.ico", "/robots.txt", "/healthz", "/logout", "/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp":
		return "web"
	case "/auth/request", "/auth/link", "/auth/entry", "/auth/confirm", "/oauth/register", "/oauth/token", "/oauth/authorize":
		return "login"
	case "/mcp":
		return "mcp"
	case "/api/read":
		return "api"
	case "/settings":
		switch r.URL.Query().Get("view") {
		case "import", "export":
			return "file"
		}
		if r.Method == "POST" {
			return "save"
		}
		if r.URL.Query().Get("tab") == "calculator" {
			if strings.TrimSpace(r.URL.Query().Get("q")) != "" {
				return "search"
			}
			if view := r.URL.Query().Get("view"); view == "" || view == "products" || view == "inbox" {
				return "catalog"
			}
		}
		return "web"
	}
	if strings.Contains(p, ".") {
		return ""
	}
	if strings.HasPrefix(p, "/settings/") {
		return "save"
	}
	if strings.HasPrefix(p, "/api/content-factory/") {
		return "api"
	}
	return ""
}

type quota struct {
	burst        int
	period       time.Duration
	simultaneous int
}

var limits = map[string]quota{
	"web":     {40, time.Second * 10, 8},
	"login":   {15, time.Minute, 4},
	"file":    {8, time.Minute, 2},
	"save":    {30, time.Minute, 4},
	"api":     {60, time.Second * 10, 6},
	"mcp":     {60, time.Second * 10, 8},
	"catalog": {45, time.Minute, 6},
	"search":  {20, time.Minute, 4},
	"":        {12, time.Minute, 2},
}

type bucket struct {
	credit float64
	last   time.Time
	active int
}
type client struct {
	buckets            map[string]*bucket
	seen, since, until time.Time
	errors, active     int
}
type guard struct {
	sync.Mutex
	clients map[netip.Addr]*client
	nextGC  time.Time
	active  int
}

func (g *guard) acquire(ip netip.Addr, name string, now time.Time) (func(bool), time.Duration, string) {
	g.Lock()
	defer g.Unlock()
	if ip.Is6() {
		ip = netip.PrefixFrom(ip, 64).Masked().Addr()
	}
	if g.clients == nil {
		g.clients = make(map[netip.Addr]*client)
	}
	if !now.Before(g.nextGC) {
		for k, c := range g.clients {
			if c.active == 0 && now.Sub(c.seen) > 5*time.Minute {
				delete(g.clients, k)
			}
		}
		g.nextGC = now.Add(time.Minute)
	}
	c := g.clients[ip]
	if c == nil {
		if len(g.clients) >= 16384 {
			return nil, time.Minute, "rate"
		}
		c = &client{buckets: make(map[string]*bucket), since: now}
		g.clients[ip] = c
	}
	c.seen = now
	if now.Before(c.until) {
		return nil, c.until.Sub(now), "scanner"
	}
	q := limits[name]
	b := c.buckets[name]
	capacity := float64(q.burst)
	if b == nil {
		b = &bucket{credit: capacity, last: now}
		c.buckets[name] = b
	}
	b.credit = min(capacity, b.credit+now.Sub(b.last).Seconds()*capacity/q.period.Seconds())
	b.last = now
	if b.credit < 1 {
		return nil, time.Duration((1-b.credit)*float64(q.period)/capacity) + 1, "rate"
	}
	if b.active >= q.simultaneous || c.active >= 12 || g.active >= 32 {
		return nil, time.Second, "rate"
	}
	b.credit--
	b.active++
	c.active++
	g.active++
	return func(suspicious bool) {
		g.Lock()
		defer g.Unlock()
		b.active--
		c.active--
		g.active--
		if suspicious {
			if now.Sub(c.since) >= time.Minute {
				c.since = now
				c.errors = 0
			}
			c.errors++
			if c.errors >= 8 {
				c.until = now.Add(2 * time.Minute)
				c.errors = 0
			}
		}
	}, 0, ""
}
