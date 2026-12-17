package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"syscall"

	semver "github.com/Masterminds/semver/v3"
	pullrequests "github.com/loft-sh/github-actions/linear-release-sync/changelog/pull-requests"
	"github.com/loft-sh/github-actions/linear-release-sync/changelog/releases"
	"github.com/shurcooL/githubv4"
	"golang.org/x/oauth2"
)

// The API endpoints, variables so tests can point them at fakes.
var (
	githubGraphQLURL = "https://api.github.com/graphql"
	linearGraphQLURL = "https://api.linear.app/graphql"
)

var (
	ErrMissingGitHubToken = errors.New("github token must be set")
	ErrMissingLinearToken = errors.New("linear token must be set")
	ErrMissingReleaseTag  = errors.New("release tag must be set")
	ErrMissingRepo        = errors.New("repo must be set")
)

func main() {
	if err := run(context.Background(), io.Writer(os.Stderr), os.Args); err != nil {
		fmt.Fprintf(os.Stderr, "%s\n", err)
		os.Exit(1)
	}
}

func run(
	ctx context.Context,
	stderr io.Writer,
	args []string,
) error {
	flagset := flag.NewFlagSet(args[0], flag.ExitOnError)
	var (
		owner                    = flagset.String("owner", "loft-sh", "The GitHub owner of the repository")
		repo                     = flagset.String("repo", "", "The GitHub repository name")
		githubToken              = flagset.String("token", "", "The GitHub token to use for authentication")
		previousTag              = flagset.String("previous-tag", "", "The previous tag to generate the changelog for (if not set, the last stable release will be used)")
		releaseTag               = flagset.String("release-tag", "", "The tag of the new release")
		debug                    = flagset.Bool("debug", false, "Enable debug logging")
		linearToken              = flagset.String("linear-token", "", "The Linear token to use for authentication")
		releasedStateName        = flagset.String("released-state-name", "Released", "The name of the state to use for the released state")
		readyForReleaseStateName = flagset.String("ready-for-release-state-name", "Ready for Release", "The name of the state that indicates an issue is ready to be released")
		dryRun                   = flagset.Bool("dry-run", false, "Do not actually move issues to the released state")
		strictFiltering          = flagset.Bool("strict-filtering", true, "Only include PRs that were actually merged before the release was published (recommended to avoid false positives)")
		linearTeams              = flagset.String("linear-teams", "", "Comma-separated list of Linear team names to process (optional, default: all)")
		linearProjects           = flagset.String("linear-projects", "", "Comma-separated list of Linear project names to process (optional, default: all)")
	)
	if err := flagset.Parse(args[1:]); err != nil {
		return fmt.Errorf("parse flags: %w", err)
	}

	if *githubToken == "" {
		*githubToken = os.Getenv("GITHUB_TOKEN")
	}

	if *linearToken == "" {
		*linearToken = os.Getenv("LINEAR_TOKEN")
	}

	if *githubToken == "" {
		return ErrMissingGitHubToken
	}

	if *repo == "" {
		return ErrMissingRepo
	}

	if *releaseTag == "" {
		return ErrMissingReleaseTag
	}

	if *linearToken == "" {
		return ErrMissingLinearToken
	}

	leveler := slog.LevelVar{}
	leveler.Set(slog.LevelInfo)
	if *debug {
		leveler.Set(slog.LevelDebug)
	}

	logger := slog.New(slog.NewTextHandler(stderr, &slog.HandlerOptions{
		Level: &leveler,
	}))

	teamFilter := parseCSV(*linearTeams)
	projectFilter := parseCSV(*linearProjects)

	if len(teamFilter) > 0 {
		logger.Info("Filtering by teams", "teams", *linearTeams)
	}
	if len(projectFilter) > 0 {
		logger.Info("Filtering by projects", "projects", *linearProjects)
	}

	ctx, stop := signal.NotifyContext(ctx, os.Interrupt, syscall.SIGTERM)
	defer stop()

	httpClient := oauth2.NewClient(ctx, oauth2.StaticTokenSource(
		&oauth2.Token{
			AccessToken: *githubToken,
		},
	))

	gqlClient := githubv4.NewEnterpriseClient(githubGraphQLURL, httpClient)

	currentRelease, err := releases.FetchReleaseByTag(ctx, gqlClient, *owner, *repo, *releaseTag)
	if err != nil {
		return fmt.Errorf("fetch release by tag: %w", err)
	}

	if currentRelease.TagName != *releaseTag {
		return fmt.Errorf("release not found: %s", *releaseTag)
	}

	linearClient := NewLinearClient(ctx, *linearToken, logger)

	// Start the customer announcement for a stable patch release once the
	// release is confirmed published. Deferred so it runs on every exit below,
	// even when the issue sync fails; it never fails the sync itself. A draft
	// has no publish date and is not announced. The remedy does not offer to
	// start the task by hand, since R8 would then announce the draft.
	if currentRelease.PublishedAt.IsZero() {
		logger.Warn("Release is not published, not starting the announce task",
			"releaseTag", currentRelease.TagName,
			"remedy", "publish the release, then re-run the sync to start the announcement")
	} else {
		defer linearClient.StartAnnounceTask(ctx, *repo, currentRelease.TagName, *dryRun)
	}

	var stableTag string

	if *previousTag != "" {
		release, err := releases.FetchReleaseByTag(ctx, gqlClient, *owner, *repo, *previousTag)
		if err != nil {
			return fmt.Errorf("fetch release by tag: %w", err)
		}

		stableTag = release.TagName
	} else {
		if prevRelease, err := releases.LastStableReleaseBeforeTag(ctx, gqlClient, *owner, *repo, *releaseTag); err != nil {
			return fmt.Errorf("get last stable release before tag: %w", err)
		} else if prevRelease != "" {
			stableTag = prevRelease
		} else {
			stableTag, _, err = releases.LastStableRelease(ctx, gqlClient, *owner, *repo)
			if err != nil {
				return fmt.Errorf("get last stable release: %w", err)
			}
		}
	}

	if stableTag == "" {
		return errors.New("no stable release found")
	}

	logger.Info("Last stable release", "stableTag", stableTag)

	prs, err := pullrequests.FetchAllPRsBetween(ctx, gqlClient, *owner, *repo, stableTag, *releaseTag)
	if err != nil {
		return fmt.Errorf("fetch all PRs until: %w", err)
	}

	// Fetch valid team keys early to filter false positive issue IDs
	teams, err := linearClient.ListTeams(ctx)
	if err != nil {
		return fmt.Errorf("fetch linear teams: %w", err)
	}
	validTeamKeys := make(ValidTeamKeys)
	for _, team := range teams {
		validTeamKeys[strings.ToLower(team.Key)] = struct{}{}
	}
	logger.Debug("Loaded valid team keys", "count", len(validTeamKeys), "keys", teams)

	var pullRequests []LinearPullRequest
	if *strictFiltering {
		// Filter PRs to only include those that were actually part of this release
		filteredPRs, err := pullrequests.FetchPRsForRelease(ctx, gqlClient, *owner, *repo, stableTag, *releaseTag, currentRelease.PublishedAt.Time)
		if err != nil {
			return fmt.Errorf("filter PRs for release: %w", err)
		}
		pullRequests = NewLinearPullRequests(filteredPRs, validTeamKeys)
		logger.Info("Found merged pull requests for release", "total", len(prs), "filtered", len(pullRequests), "previous", stableTag, "current", *releaseTag)
	} else {
		// Use all PRs between tags (original behavior)
		pullRequests = NewLinearPullRequests(prs, validTeamKeys)
		logger.Info("Found merged pull requests between releases", "count", len(pullRequests), "previous", stableTag, "current", *releaseTag)
	}

	releasedIssues := []string{}

	for _, pr := range pullRequests {
		if issueIDs := pr.IssueIDs(); len(issueIDs) > 0 {
			for _, issueID := range issueIDs {
				releasedIssues = append(releasedIssues, issueID)
				logger.Debug("Found issue in pull request", "issueID", issueID, "pr", pr.Number)
			}
		}
	}

	// Deduplicate issue IDs. The same issue can appear more than once in one PR
	// body or across multiple PRs.
	releasedIssues = deduplicateIssueIDs(releasedIssues)

	logger.Info("Found issues in pull requests", "count", len(releasedIssues))

	// Classify the release as shippable from its tag name (DEVOPS-1006). vCluster
	// publishes backport patches like v0.28.2-patch.1 that must be treated as real
	// releases; -rc/-alpha/-beta/-dev/-pre/-next tags are prereleases and are skipped.
	// The tag is the signal rather than GitHub's prerelease flag because that flag is
	// human-set and a release is often published as a prerelease first and promoted to
	// stable later, so it is not reliable at sync time.
	isStable := releaseIsStable(currentRelease.TagName)
	logger.Info("Release stability", "releaseTag", currentRelease.TagName, "isStable", isStable)

	syncer := &issueSyncer{
		client:                   &linearClient,
		logger:                   logger,
		teamFilter:               teamFilter,
		projectFilter:            projectFilter,
		teamFilterRaw:            *linearTeams,
		projectFilterRaw:         *linearProjects,
		releasedStateName:        *releasedStateName,
		readyForReleaseStateName: *readyForReleaseStateName,
		releaseTag:               currentRelease.TagName,
		releaseDate:              currentRelease.PublishedAt.Format("2006-01-02"),
		isStable:                 isStable,
		dryRun:                   *dryRun,
	}

	failedCount, syncErr := processIssues(releasedIssues, func(issueID string) error {
		return syncer.syncIssue(ctx, issueID)
	})

	logger.Info("Linear sync completed", "processed", len(releasedIssues), "released", syncer.released, "skipped", syncer.skipped, "failed", failedCount)
	return syncErr
}

// issueSyncer applies the release to one Linear issue at a time and counts the outcomes.
type issueSyncer struct {
	client                   *LinearClient
	logger                   *slog.Logger
	teamFilter               caseInsensitiveSet
	projectFilter            caseInsensitiveSet
	teamFilterRaw            string
	projectFilterRaw         string
	releasedStateName        string
	readyForReleaseStateName string
	releaseTag               string
	releaseDate              string
	isStable                 bool
	dryRun                   bool

	// releasedStateIDByTeam caches team name -> released state ID.
	releasedStateIDByTeam map[string]string
	// releasedStateMissByTeam caches team name -> ErrNoWorkflowFound, so a team without the state is looked up once.
	releasedStateMissByTeam map[string]error
	released                int
	skipped                 int
}

// releasedStateID returns the released state ID for a team, looking it up once.
func (s *issueSyncer) releasedStateID(ctx context.Context, teamName string) (string, error) {
	if err, ok := s.releasedStateMissByTeam[teamName]; ok {
		return "", err
	}
	if stateID, ok := s.releasedStateIDByTeam[teamName]; ok {
		return stateID, nil
	}
	stateID, err := s.client.WorkflowStateID(ctx, s.releasedStateName, teamName)
	if errors.Is(err, ErrNoWorkflowFound) {
		if s.releasedStateMissByTeam == nil {
			s.releasedStateMissByTeam = make(map[string]error)
		}
		s.releasedStateMissByTeam[teamName] = err
	}
	if err != nil {
		return "", err
	}
	if s.releasedStateIDByTeam == nil {
		s.releasedStateIDByTeam = make(map[string]string)
	}
	s.releasedStateIDByTeam[teamName] = stateID
	s.logger.Debug("Found released workflow ID for team", "team", teamName, "workflowID", stateID)
	return stateID, nil
}

// syncIssue applies the release to one issue. Filtered, archived and unreleasable issues count as skipped, not failed.
func (s *issueSyncer) syncIssue(ctx context.Context, issueID string) error {
	issueDetails, err := s.client.GetIssueDetails(ctx, issueID)
	if err != nil {
		s.logger.Error("Failed to get issue details", "issueID", issueID, "error", err)
		return err
	}

	if len(s.teamFilter) > 0 && !s.teamFilter.Contains(issueDetails.TeamName) {
		s.logger.Debug("Skipping issue from different team", "issueID", issueID, "team", issueDetails.TeamName, "filter", s.teamFilterRaw)
		s.skipped++
		return nil
	}

	if len(s.projectFilter) > 0 && !s.projectFilter.Contains(issueDetails.ProjectName) {
		s.logger.Debug("Skipping issue from different project", "issueID", issueID, "project", issueDetails.ProjectName, "filter", s.projectFilterRaw)
		s.skipped++
		return nil
	}

	// Linear rejects comments on archived issues, and released backport copies get archived routinely.
	if issueDetails.Archived {
		s.logger.Info("Skipping archived issue", "issueID", issueID, "state", issueDetails.StateName)
		s.skipped++
		return nil
	}

	releasedStateID, err := s.releasedStateID(ctx, issueDetails.TeamName)
	// A team without the released state (Customer Engineering ends at Done) cannot be released.
	// A ready issue there still fails: its team, or the released-state-name input, is misconfigured.
	if errors.Is(err, ErrNoWorkflowFound) && issueDetails.StateName != s.readyForReleaseStateName {
		s.logger.Info("Skipping issue from a team without a released state", "issueID", issueID, "team", issueDetails.TeamName)
		s.skipped++
		return nil
	}
	if err != nil {
		s.logger.Error("Failed to get released state for team", "issueID", issueID, "team", issueDetails.TeamName, "error", err)
		return err
	}

	if err := s.client.MoveIssueToState(ctx, s.dryRun, issueID, issueDetails, releasedStateID, s.readyForReleaseStateName, s.releaseTag, s.releaseDate, s.isStable); err != nil {
		s.logger.Error("Failed to move issue to state", "issueID", issueID, "error", err)
		return err
	}
	s.released++
	return nil
}

// processIssues attempts every issue even when an earlier one fails.
func processIssues(issueIDs []string, process func(string) error) (int, error) {
	failed := 0
	for _, issueID := range issueIDs {
		if process(issueID) != nil {
			failed++
		}
	}
	if failed > 0 {
		return failed, fmt.Errorf("linear sync failed for %d issue(s)", failed)
	}
	return 0, nil
}

// caseInsensitiveSet is a set of strings that supports case-insensitive lookup.
type caseInsensitiveSet map[string]struct{}

// parseCSV parses a comma-separated string into a caseInsensitiveSet.
// Returns an empty set for empty input.
func parseCSV(csv string) caseInsensitiveSet {
	s := make(caseInsensitiveSet)
	for _, item := range strings.Split(csv, ",") {
		item = strings.TrimSpace(item)
		if item != "" {
			s[strings.ToLower(item)] = struct{}{}
		}
	}
	return s
}

// Contains checks if the set contains the given value (case-insensitive).
func (s caseInsensitiveSet) Contains(value string) bool {
	_, ok := s[strings.ToLower(value)]
	return ok
}

// releaseIsStable reports whether a release tag should be treated as a shippable
// stable release, classified from the tag name. A tag is stable when it has no semver
// prerelease component (e.g. v0.34.4) or when that component is the vCluster backport
// patch marker "patch" / "patch.N": vCluster publishes patches like v0.28.2-patch.1 that
// are semver-prereleases by suffix but are real releases. Everything else with a
// prerelease component (-rc/-alpha/-beta/-dev/-pre/-next) is a prerelease and is skipped.
// A non-semver tag is treated as not stable.
//
// The tag is used rather than GitHub's prerelease flag (DEVOPS-1006): that flag is
// human-set and a release is often published as a prerelease first and promoted to
// stable later, so it is not a reliable signal at sync time.
func releaseIsStable(tag string) bool {
	v, err := semver.NewVersion(tag)
	if err != nil {
		return false
	}
	pre := v.Prerelease()
	return pre == "" || pre == "patch" || strings.HasPrefix(pre, "patch.")
}

// deduplicateIssueIDs removes duplicate issue IDs from the slice while preserving order
func deduplicateIssueIDs(issueIDs []string) []string {
	seen := make(map[string]bool)
	result := make([]string, 0, len(issueIDs))
	for _, id := range issueIDs {
		if !seen[id] {
			seen[id] = true
			result = append(result, id)
		}
	}
	return result
}
