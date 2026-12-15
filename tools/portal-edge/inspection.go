package main

import (
	"net/http"
	"net/netip"

	"github.com/corazawaf/coraza-coreruleset/v4"
	"github.com/corazawaf/coraza/v3"
)

const directives = `
SecRuleEngine On
SecRequestBodyAccess On
SecRequestBodyLimit 4194304
SecRequestBodyInMemoryLimit 4194304
SecRequestBodyLimitAction Reject
SecRequestBodyJsonDepthLimit 32
SecRule REQUEST_HEADERS:Content-Type "(?i)^application/json(?:;|$)" "id:10001,phase:1,pass,nolog,ctl:requestBodyProcessor=JSON"
SecRule REQBODY_ERROR "!@eq 0" "id:10002,phase:2,deny,status:400,nolog"
SecResponseBodyAccess Off
SecAuditEngine Off
Include @crs-setup.conf.example
Include @owasp_crs/*.conf
`

func newInspector() (coraza.WAF, error) {
	return coraza.NewWAF(coraza.NewWAFConfig().WithRootFS(coreruleset.FS).WithDirectives(directives))
}

// Inspect only in memory. Never emit native matched-rule strings, URI, headers
// or body, including in observation mode. Internal errors always fail closed.
func inspect(waf coraza.WAF, r *http.Request, client netip.Addr, data []byte) (blocked bool, rule int, failed bool) {
	defer func() {
		if recover() != nil {
			blocked, rule, failed = false, 0, true
		}
	}()
	tx := waf.NewTransaction()
	defer tx.Close()
	tx.ProcessConnection(client.String(), 0, r.Host, 443)
	tx.SetServerName(r.Host)
	tx.ProcessURI(r.URL.RequestURI(), r.Method, r.Proto)
	tx.AddRequestHeader("Host", r.Host)
	for k, values := range r.Header {
		for _, v := range values {
			tx.AddRequestHeader(k, v)
		}
	}
	if it := tx.ProcessRequestHeaders(); it != nil {
		return true, it.RuleID, false
	}
	if len(data) > 0 {
		it, n, err := tx.WriteRequestBody(data)
		if it != nil {
			return true, it.RuleID, false
		}
		if err != nil || n != len(data) {
			return false, 0, true
		}
	}
	it, err := tx.ProcessRequestBody()
	if err != nil {
		return false, 0, true
	}
	if it != nil {
		return true, it.RuleID, false
	}
	return false, 0, false
}
