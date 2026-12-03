// Command labelfilter prints why Ginkgo cannot parse the label filter given as its only argument.
// start.sh runs it so that /test-e2e refuses such a filter before anything is dispatched.
package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/onsi/ginkgo/v2/types"
)

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

// run returns 0 when the filter parses, 3 with the parser's reason on stdout when it does not, and 2 on misuse.
// The Go runtime exits 1 when the binary cannot start, so a rejection must not use 1.
func run(args []string, stdout, stderr io.Writer) int {
	if len(args) != 1 {
		fmt.Fprintln(stderr, "usage: labelfilter <ginkgo-label-filter>")
		return 2
	}
	if reason := parseError(args[0]); reason != "" {
		fmt.Fprintln(stdout, reason)
		return 3
	}
	return 0
}

// parseError returns the parser's one-line reason, or "" when Ginkgo accepts the filter.
func parseError(filter string) string {
	_, err := types.ParseLabelFilter(filter)
	if err == nil {
		return ""
	}

	// GinkgoError's own Error() carries terminal colors; its message ends with the parser's reason.
	var ginkgoErr types.GinkgoError
	if errors.As(err, &ginkgoErr) {
		return ginkgoErr.Message[strings.LastIndex(ginkgoErr.Message, "\n")+1:]
	}
	return strings.ReplaceAll(err.Error(), "\n", " ")
}
