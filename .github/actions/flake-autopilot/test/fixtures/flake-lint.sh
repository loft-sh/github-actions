#!/usr/bin/env bash
# Fails on a change that hides a flaky e2e failure instead of fixing it. Reads a unified diff from a file or stdin.
set -euo pipefail

diff_file="${1:-/dev/stdin}"

awk -v LIT='([0-9]+[ \t]*\\*[ \t]*time\\.[A-Za-z]+|time\\.[A-Za-z]+([ \t]*\\*[ \t]*[0-9]+)?|"[0-9][^"]*"|[0-9]+)' '
function fail(msg) { printf "::error::flake-lint: %s\n", msg; fails++ }
function is_comment(l) { return l ~ /^[ \t]*\/\// }
# A Ginkgo node declaration, a Label decorator, a line made only of labels, or labels followed by the closure:
# where a suite label lives. Never a comment.
function is_node(l) { return !is_comment(l) && (l ~ /(^|[^A-Za-z])(Describe|Context|When|It|Specify|DescribeTable|DescribeTableSubtree|Entry|BeforeAll|BeforeEach)\(/ || l ~ /(^|[^A-Za-z])Label\(/ || l ~ /^[ \t]*labels\.[A-Za-z0-9_]+([ \t]*,[ \t]*labels\.[A-Za-z0-9_]+)*[ \t]*,?([ \t]*func\(\)[ \t]*\{?)?[ \t]*$/) }
# Every label name on a node line, so a swap (one label for another) is seen, not only a change in count.
function count_labels(l, arr,   t) {
  t = l
  while (match(t, /labels\.[A-Za-z0-9_]+/)) { arr[substr(t, RSTART, RLENGTH)]++; t = substr(t, RSTART + RLENGTH) }
  t = l
  while (match(t, /(^|[^A-Za-z])Label\(/)) { arr["Label(...)"]++; t = substr(t, RSTART + RLENGTH) }
}
# An assertion line: an Expect, or a one-line Eventually/Consistently. The line that only opens a polling func,
# `Eventually(func(g Gomega) {`, is scaffolding around the Expect inside it and is not counted.
function is_assert(l) { return l ~ /(^|[^A-Za-z])Expect(WithOffset)?\(/ || (l ~ /(^|[^A-Za-z])(Eventually|Consistently)\(/ && l !~ /(Eventually|Consistently)\([ \t]*func\(/) }
# A line that sets how long something is waited for or how often it is polled: the Gomega and e2econstants shapes,
# and any duration in time units, so a constant or a default changes too. A sleep is a fixed delay, not a timeout.
# A literal duration as the last argument of a poll call: `Eventually(f, "30m")`, `Eventually(getX(ctx), 10*time.Minute)`,
# or the `}, time.Hour)` that closes a func literal spread over lines, in either order (`10 * time.Minute`, `time.Minute * 10`).
# The literal has to close the call, then a dot
# or the end of the line follows, so a number inside a nested call (`list(ctx, 5)`) is not one.
function positional_literal(l) { return l ~ ("(Eventually|Consistently)\\(.*,[ \t]*" LIT "[ \t]*\\)[ \t]*(\\.|$)") || l ~ ("^[ \t]*\\}[ \t]*,[ \t]*" LIT "[ \t]*\\)[ \t]*(\\.|$)") }
function is_timeout(l) { return !is_comment(l) && l !~ /time\.Sleep\(/ && (l ~ /WithTimeout\(|Within\(|WithPolling\(|PollingTimeout|PollingInterval|SetDefaultEventually|SetDefaultConsistently/ || l ~ /time\.(Millisecond|Second|Minute|Hour)/ || positional_literal(l)) }
function squash(l,   t) { t = l; gsub(/[ \t]+/, "", t); return t }
# `flake-lint: timeout <measurement>`: the measurement has to carry a number. It justifies the one statement it sits
# in or right above, however many lines that statement spans, not its neighbours and not the whole file.
function has_measurement(l) { return l ~ /flake-lint: timeout[^\n]*[0-9]/ }
# In gofmt form a statement goes on when its code ends with a dot, a comma, an opening bracket or an operator, or while a
# func literal it opened is still open (the lines inside `Eventually(func(g Gomega) {` belong to the statement around them).
function code_of(l,   c) { c = l; sub(/[ \t]*\/\/.*$/, "", c); sub(/[ \t]+$/, "", c); return c }
function ends_statement(l,   c, opens, closes) {
  c = code_of(l); opens = gsub(/\{/, "{", c); closes = gsub(/\}/, "}", c)
  if (c != "" && !stmt_started) { stmt_started = 1; stmt_poll = (c ~ /(Eventually|Consistently)\(/) }
  if (stmt_poll) depth += opens - closes
  return depth <= 0 && c != "" && c !~ /([.,(+*\/-]|&&|\|\|)$/
}
# A timeout set with a literal value, not a shared constant: the usual way a longer wait hides a flake when it is new.
function literal_timeout(l) { return !is_comment(l) && (l ~ /(WithTimeout|Within|SetDefaultEventuallyTimeout|SetDefaultConsistentlyDuration)\([ \t]*([0-9]|"[0-9]|time\.)/ || positional_literal(l) || l ~ /PollingTimeout[A-Za-z]*[ \t]*=[ \t]*([0-9]|time\.)/) }
function flush_block(   i) { for (i = 1; i <= nblk; i++) { if (!added_t[blk[i]]) added_t[blk[i]] = block_just ? 1 : 0; if (blk_lit[i]) added_lit[blk[i]] = 1 }; nblk = 0; block_just = 0; depth = 0; stmt_started = 0; stmt_poll = 0 }
/^--- / { src = $2; sub(/^a\//, "", src); next }
/^\+\+\+ / {
  file = $2; sub(/^b\//, "", file)
  if (file == "/dev/null") { in_e2e = 0; fail(src ": a file is deleted"); next }
  in_e2e = (file ~ /^e2e\//)
  if (!in_e2e) fail(file ": a flake fix changes only files under e2e/")
  next
}
/^rename from / { f = substr($0, 13); if (f !~ /^e2e\//) fail(f ": a flake fix changes only files under e2e/"); next }
/^rename to / { f = substr($0, 11); if (f !~ /^e2e\//) fail(f ": a flake fix changes only files under e2e/"); next }
/^@@/ { flush_block(); next }
/^diff / || /^index / || /^similarity / { next }
!in_e2e { next }
/^\+/ {
  line = substr($0, 2)
  if (has_measurement(line)) block_just = 1
  if (is_comment(line)) {
    # Commented-out code: a comment that starts with the call. A comment that only mentions an assertion is prose.
    if (line ~ /^[ \t]*\/\/[ \t]*[A-Za-z_.]*(Expect|Eventually|Consistently)\(/) fail(file ": an assertion is commented out")
    next
  }
  # A fixed delay: a sleep, or time.After anywhere but as the tick of a poll loop, `case <-time.After(<interval>):`.
  if (line ~ /time\.Sleep\(/ || (line ~ /time\.After\(/ && !(line ~ /^[ \t]*case[ \t]+<-[ \t]*time\.After\(/ && line ~ /[Pp]oll|[Ii]nterval|[Tt]ick/))) fail(file ": a fixed delay added")
  if (line ~ /FlakeAttempts\(|MustPassRepeatedly\(/) fail(file ": FlakeAttempts or MustPassRepeatedly added")
  if (line ~ /(^|[^A-Za-z])(ginkgo\.)?(Skip|XIt|PIt|XSpecify|PSpecify|XDescribe|PDescribe|XDescribeTable|PDescribeTable|XContext|PContext|XWhen|PWhen|XEntry|PEntry)\(/ || line ~ /(^|[^A-Za-z.])(ginkgo\.)?Pending[ \t]*([,)]|$)/) fail(file ": a spec or step is skipped")
  if (line ~ /^[ \t]*\/\*/) fail(file ": a block comment is added")
  if (is_assert(line)) added_asserts++
  if (line ~ /(^|[^A-Za-z])Consistently\(/) added_cons++
  if (is_timeout(line)) { blk[++nblk] = file SUBSEP squash(line); blk_lit[nblk] = literal_timeout(line) }
  if (is_node(line)) count_labels(line, added_labels)
  if (ends_statement(line)) flush_block()
  next
}
/^-/ {
  flush_block()
  line = substr($0, 2)
  if (is_comment(line)) next
  if (is_assert(line)) removed_asserts++
  if (line ~ /(^|[^A-Za-z])Consistently\(/) removed_cons++
  if (is_timeout(line)) { removed_timeout[file] = 1; removed_t[file SUBSEP squash(line)] = 1 }
  if (is_node(line)) count_labels(line, removed_labels)
  next
}
{ flush_block() }
END {
  flush_block()
  if (removed_asserts > added_asserts) fail("assertions removed: " removed_asserts " removed, " added_asserts + 0 " added")
  if (removed_cons > added_cons) fail("Consistently checks removed: " removed_cons " removed, " added_cons + 0 " added; a check that the state holds is not a wait")
  for (k in added_t) { split(k, p, SUBSEP); if (!(k in removed_t) && !added_t[k]) { if (removed_timeout[p[1]]) changed[p[1]] = 1; else if (added_lit[k]) added_new[p[1]] = 1 } }
  for (f in changed) fail(f ": a timeout or polling interval changed without a \"flake-lint: timeout <measurement>\" comment on or above the line")
  for (f in added_new) if (!changed[f]) fail(f ": a timeout added with a literal value without a \"flake-lint: timeout <measurement>\" comment on or above the line; a shared constant needs none")
  for (n in removed_labels) if (removed_labels[n] > added_labels[n]) fail("labels removed: " n " (" removed_labels[n] " removed, " added_labels[n] + 0 " added); a spec taken out of a suite is not fixed")
  if (fails) exit 1
  print "flake-lint: clean"
}' "$diff_file"
