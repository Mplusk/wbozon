package main

import (
	"fmt"
	"net/netip"
	"os"
	"regexp"
	"sync"
	"time"

	maxminddb "github.com/oschwald/maxminddb-golang/v2"
)

type countrySource interface {
	country(netip.Addr) string
}

var countryCode = regexp.MustCompile(`^[A-Z]{2}$`)

type geoDatabase struct {
	path     string
	mu       sync.Mutex
	db       *maxminddb.Reader
	checked  time.Time
	modified time.Time
	size     int64
}

func (g *geoDatabase) available() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.db != nil
}

func openGeo(path string) (*maxminddb.Reader, error) {
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() || info.Size() < 1024 || info.Size() > 32<<20 {
		return nil, fmt.Errorf("invalid country database")
	}
	data, err := os.ReadFile(path)
	if err != nil || int64(len(data)) != info.Size() {
		return nil, fmt.Errorf("cannot read country database")
	}
	db, err := maxminddb.OpenBytes(data)
	if err != nil {
		return nil, err
	}
	if db.Metadata.IPVersion != 6 || db.Metadata.NodeCount < 1000 {
		db.Close()
		return nil, fmt.Errorf("country database metadata is invalid")
	}
	if err := db.Verify(); err != nil {
		db.Close()
		return nil, err
	}
	return db, nil
}

// The updater atomically replaces the verified file. The current reader stays
// usable until the replacement passes validation. No address leaves this host.
func (g *geoDatabase) country(ip netip.Addr) string {
	if g == nil || !ip.IsValid() || ip.IsPrivate() || ip.IsLoopback() || !ip.IsGlobalUnicast() {
		return "ZZ"
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if time.Since(g.checked) >= time.Minute || g.checked.IsZero() {
		g.checked = time.Now()
		info, err := os.Stat(g.path)
		if err == nil && (g.db == nil || !g.modified.Equal(info.ModTime()) || g.size != info.Size()) {
			if next, err := openGeo(g.path); err == nil {
				previous := g.db
				g.db, g.modified, g.size = next, info.ModTime(), info.Size()
				if previous != nil {
					previous.Close()
				}
			}
		}
	}
	if g.db == nil {
		return "ZZ"
	}
	var row struct {
		Country struct {
			ISOCode string `maxminddb:"iso_code"`
		} `maxminddb:"country"`
	}
	if err := g.db.Lookup(ip).Decode(&row); err != nil || !countryCode.MatchString(row.Country.ISOCode) {
		return "ZZ"
	}
	return row.Country.ISOCode
}
