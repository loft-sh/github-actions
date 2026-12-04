package main

import (
	"bytes"
	"strings"
	"testing"
)

func TestParseError(t *testing.T) {
	tests := []struct {
		filter string
		reason string
	}{
		{filter: ""},
		{filter: "snapshots"},
		{filter: "managementv1: containsAny audit"},
		{filter: "(managementv1: containsAny audit)"},
		{filter: "feature: containsAny {connector, os-image} || core"},
		{filter: "(feature: containsAny {connector, os-image} || core)"},
		{filter: `"managementv1: audit"`, reason: `Invalid set operation 'audit"'`},
		{filter: "managementv1: audit", reason: "Invalid set operation 'audit'"},
		{filter: "core && ", reason: "Unexpected EOF"},
		{filter: "sync || /snapshots"},
		{filter: "(sync || /snapshots)", reason: "Mismatched '('"},
	}

	for _, tt := range tests {
		got := parseError(tt.filter)
		if tt.reason == "" && got != "" {
			t.Errorf("parseError(%q) = %q, want no error", tt.filter, got)
		}
		if !strings.Contains(got, tt.reason) || strings.ContainsAny(got, "\x1b\n") {
			t.Errorf("parseError(%q) = %q, want one plain line containing %q", tt.filter, got, tt.reason)
		}
	}
}

// start.sh relies on the exit code and on the reason being printed to stdout.
func TestRun(t *testing.T) {
	tests := []struct {
		args       []string
		want       int
		wantStdout string
	}{
		{args: []string{"managementv1: containsAny audit"}, want: 0},
		{args: []string{"(managementv1: containsAny audit)"}, want: 0},
		{args: []string{"managementv1: audit"}, want: 3, wantStdout: "Invalid set operation 'audit'.\n"},
		{args: nil, want: 2},
		{args: []string{"a", "b"}, want: 2},
	}

	for _, tt := range tests {
		var stdout, stderr bytes.Buffer
		if got := run(tt.args, &stdout, &stderr); got != tt.want {
			t.Errorf("run(%q) = %d, want %d", tt.args, got, tt.want)
		}
		if stdout.String() != tt.wantStdout {
			t.Errorf("run(%q) printed %q to stdout, want %q", tt.args, stdout.String(), tt.wantStdout)
		}
	}
}
