package main

import (
	"encoding/json"
	"os"
	"sync"
	"time"
)

type profileControl struct {
	path    string
	mu      sync.Mutex
	checked time.Time
	enabled map[string]bool
}

var crsProfiles = map[string]bool{
	"web": true, "login": true, "api": true, "mcp": true,
	"save": true, "file": true, "catalog": true, "search": true,
}

// Invalid or unreadable policy never turns on blocking.
func (p *profileControl) blocks(name string) bool {
	if p == nil || p.path == "" || !crsProfiles[name] {
		return false
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.checked.IsZero() || time.Since(p.checked) >= 15*time.Second {
		p.checked = time.Now()
		p.enabled = nil
		info, err := os.Stat(p.path)
		if err == nil && info.Mode().IsRegular() && info.Size() <= 4096 {
			raw, err := os.ReadFile(p.path)
			var record struct {
				Profiles []string `json:"profiles"`
			}
			if err == nil && json.Unmarshal(raw, &record) == nil {
				items := make(map[string]bool)
				for _, v := range record.Profiles {
					if !crsProfiles[v] {
						items = nil
						break
					}
					items[v] = true
				}
				p.enabled = items
			}
		}
	}
	return p.enabled[name]
}
