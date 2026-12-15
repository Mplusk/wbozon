package main

import (
	"bytes"
	"log"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/corazawaf/coraza-coreruleset/v4"
	"github.com/corazawaf/coraza/v3"
)

type fixedCountry string

func (v fixedCountry) country(netip.Addr) string { return string(v) }

func TestSeparateCatalogueAndSearch(t *testing.T) {
	for _, tc := range []struct{ path, want string }{
		{"/settings?tab=calculator", "catalog"},
		{"/settings?tab=calculator&view=inbox", "catalog"},
		{"/settings?tab=calculator&q=лампа", "search"},
		{"/settings?tab=calculator&view=card&article=1", "web"},
		{"/settings?tab=calculator&view=export", "file"},
		{"/mcp", "mcp"},
		{"/auth/request", "login"},
	} {
		if got := profile(synthetic(tc.path, "")); got != tc.want {
			t.Errorf("%s got %s", tc.path, got)
		}
	}
}

func TestCountryBlockAndAnonymizedEvents(t *testing.T) {
	e := fixture(t)
	var logs bytes.Buffer
	old := log.Writer()
	defer log.SetOutput(old)
	log.SetOutput(&logs)
	for _, country := range []string{"CN", "UA"} {
		e.geo = fixedCountry(country)
		if got := run(e, synthetic("/mcp", "{}")); got.Code != 403 {
			t.Fatalf("%s accepted", country)
		}
	}
	e.geo = fixedCountry("RU")
	if got := run(e, synthetic("/mcp", "{}")); got.Code != 204 {
		t.Fatal("nonblocked country refused")
	}
	e.geo = fixedCountry("ZZ")
	if got := run(e, synthetic("/mcp", "{}")); got.Code != 204 {
		t.Fatal("unknown country refused")
	}
	if !strings.Contains(logs.String(), "country=CN decision=geo") || strings.Contains(logs.String(), "192.0.2.1") {
		t.Fatal("wrong logging")
	}
}

func TestStagedProfilesRemainIndependent(t *testing.T) {
	path := filepath.Join(t.TempDir(), "profiles.json")
	p := &profileControl{path: path}
	if p.blocks("mcp") {
		t.Fatal("missing policy enables a block")
	}
	if err := os.WriteFile(path, []byte(`{"profiles":["web","login"]}`), 0600); err != nil {
		t.Fatal(err)
	}
	p.checked = time.Time{}
	if !p.blocks("web") || p.blocks("mcp") {
		t.Fatal("wrong scope")
	}
	if err := os.WriteFile(path, []byte(`{"profiles":["web","invalid"]}`), 0600); err != nil {
		t.Fatal(err)
	}
	p.checked = time.Time{}
	if p.blocks("web") {
		t.Fatal("invalid policy must fail open")
	}
}

func TestSelectiveOWASPBlocksOnlyChosenProfile(t *testing.T) {
	e := fixture(t)
	waf, err := coraza.NewWAF(coraza.NewWAFConfig().WithRootFS(coreruleset.FS).WithDirectives(directives +
		"\nSecRule ARGS:json.fixture \"@streq PORTAL_TEST\" \"id:10003,phase:2,deny,status:403,nolog\"\n"))
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "profiles.json")
	if err := os.WriteFile(path, []byte(`{"profiles":["web"]}`), 0600); err != nil {
		t.Fatal(err)
	}
	e.waf, e.blocking, e.control = waf, false, &profileControl{path: path}
	body := `{"fixture":"PORTAL_TEST"}`
	if run(e, synthetic("/", body)).Code != 403 {
		t.Fatal("selected profile did not block")
	}
	if run(e, synthetic("/mcp", body)).Code != 204 {
		t.Fatal("unselected profile should observe")
	}
}

func TestRealCountryDatabase(t *testing.T) {
	path := os.Getenv("EDGE_TEST_GEO_DB")
	if path == "" {
		t.Skip("set EDGE_TEST_GEO_DB to a validated DB-IP file")
	}
	reader, err := openGeo(path)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	found := map[string]netip.Addr{}
	for result := range reader.Networks() {
		var row struct {
			Country struct {
				ISO string `maxminddb:"iso_code"`
			} `maxminddb:"country"`
		}
		if result.Decode(&row) != nil {
			continue
		}
		ip := result.Prefix().Addr()
		if (row.Country.ISO == "CN" || row.Country.ISO == "UA") && ip.IsGlobalUnicast() && !ip.IsPrivate() {
			family := "-v4"
			if ip.Is6() {
				family = "-v6"
			}
			found[row.Country.ISO+family] = ip
		}
		if len(found) == 4 {
			break
		}
	}
	g := &geoDatabase{path: path}
	for _, name := range []string{"CN-v4", "CN-v6", "UA-v4", "UA-v6"} {
		ip, ok := found[name]
		if !ok || g.country(ip) != name[:2] {
			t.Errorf("%s not recognized", name)
		}
	}
	if g.country(netip.MustParseAddr("127.0.0.1")) != "ZZ" {
		t.Error("private address classified")
	}
}
