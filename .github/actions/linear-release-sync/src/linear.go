package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strings"

	"github.com/shurcooL/graphql"
)

var ErrNoWorkflowFound = errors.New("no workflow state found")

// releaseAction is the decision MoveIssueToState makes for a single issue. It is
// derived purely from the issue's current state and the release's stability so the
// branching can be unit-tested without a live Linear client.
type releaseAction int

const (
	// actionSkip leaves the issue untouched: a CVE, an issue already released on a
	// prior prerelease, or an issue that is not ready and shipped only in a prerelease.
	actionSkip releaseAction = iota
	// actionMoveToReleased moves the issue to Released and adds the "first released" comment.
	actionMoveToReleased
	// actionStableComment means the issue is already released and this is a stable
	// release, so (subject to the tag-scoped dedup check) add the "Now available in
	// stable release" comment.
	actionStableComment
	// actionCommentOnly means the issue's PRs shipped in this (stable) release but the
	// issue is not in the ready-for-release state, so it is NOT moved. Add a status-neutral
	// "Shipped in" comment (subject to the tag-scoped dedup check) so the shipment is
	// tracked without claiming the issue is done. DEVOPS-1099.
	actionCommentOnly
)

func (a releaseAction) String() string {
	switch a {
	case actionSkip:
		return "skip"
	case actionMoveToReleased:
		return "move-to-released"
	case actionStableComment:
		return "stable-comment"
	case actionCommentOnly:
		return "comment-only"
	default:
		return fmt.Sprintf("releaseAction(%d)", int(a))
	}
}

// decideReleaseAction determines what to do for an issue from its current state and the
// release's stability, independent of any Linear API call. The tag-scoped dedup check
// for actionStableComment is applied separately by the caller because it needs to fetch
// the issue's comments. isStable is classified from the release tag (see releaseIsStable
// in main.go): -patch.N backports are stable and must reach actionStableComment, while
// -rc/-alpha are not. DEVOPS-1006 regression guard.
func decideReleaseAction(issueID string, alreadyReleased, isStable, inReadyForRelease bool) releaseAction {
	// (ThomasK33): Skip CVEs
	if strings.HasPrefix(strings.ToLower(issueID), "cve") {
		return actionSkip
	}

	if alreadyReleased {
		// Already released on a prior prerelease: nothing to do. A stable release adds
		// a one-time "now available in stable" comment instead.
		if !isStable {
			return actionSkip
		}
		return actionStableComment
	}

	// Not released yet.
	if inReadyForRelease {
		return actionMoveToReleased
	}

	// Not released and not ready for release: the issue's PRs shipped in this release but
	// it is not marked ready, so it must not be moved to Released. On a stable release,
	// post a status-neutral "Shipped in" comment so the shipment is still tracked (a docs
	// PR or follow-up can move an issue back out of the ready set, so it would otherwise be
	// silently skipped). On a prerelease, stay quiet to avoid re-commenting on the same
	// not-ready issue for every RC. DEVOPS-1099.
	if isStable {
		return actionCommentOnly
	}
	return actionSkip
}

// AvailableWorkflowState lists all workflow states for a team (for debugging)
type AvailableWorkflowState struct {
	Name string
	Team string
}

// AvailableTeam lists a team with its key (for debugging)
type AvailableTeam struct {
	Name string
	Key  string
}

type LinearClient struct {
	client *graphql.Client
	logger *slog.Logger
}

var _ http.RoundTripper = (*transport)(nil)

type transport struct {
	token string
}

// RoundTrip implements http.RoundTripper.
func (t *transport) RoundTrip(req *http.Request) (*http.Response, error) {
	req.Header.Set("Authorization", t.token)
	return http.DefaultTransport.RoundTrip(req)
}

// NewLinearClient creates a new LinearClient.
func NewLinearClient(ctx context.Context, token string, logger *slog.Logger) LinearClient {
	httpClient := &http.Client{
		Transport: &transport{token: token},
	}
	client := graphql.NewClient(linearGraphQLURL, httpClient)

	return LinearClient{client: client, logger: logger}
}

// ListTeams returns all available teams, paginating through all results.
func (l *LinearClient) ListTeams(ctx context.Context) ([]AvailableTeam, error) {
	var teams []AvailableTeam
	var cursor *graphql.String

	for {
		var query struct {
			Teams struct {
				Nodes []struct {
					Name string
					Key  string
				}
				PageInfo struct {
					HasNextPage bool
					EndCursor   string
				}
			} `graphql:"teams(first: $first, after: $after)"`
		}

		variables := map[string]any{
			"first": graphql.Int(100),
			"after": cursor,
		}

		if err := l.client.Query(ctx, &query, variables); err != nil {
			return nil, fmt.Errorf("query failed: %w", err)
		}

		for _, t := range query.Teams.Nodes {
			teams = append(teams, AvailableTeam{Name: t.Name, Key: t.Key})
		}

		if !query.Teams.PageInfo.HasNextPage {
			break
		}
		endCursor := graphql.String(query.Teams.PageInfo.EndCursor)
		cursor = &endCursor
	}

	return teams, nil
}

// ListWorkflowStates returns all workflow states for a team (for debugging workflow state lookup failures)
func (l *LinearClient) ListWorkflowStates(ctx context.Context, teamName string) ([]AvailableWorkflowState, error) {
	var query struct {
		WorkflowStates struct {
			Nodes []struct {
				Name string
				Team struct {
					Name string
				}
			}
		} `graphql:"workflowStates(filter: { team: { name: { eq: $team } } })"`
	}

	variables := map[string]any{
		"team": graphql.String(teamName),
	}

	if err := l.client.Query(ctx, &query, variables); err != nil {
		return nil, fmt.Errorf("query failed: %w", err)
	}

	states := make([]AvailableWorkflowState, len(query.WorkflowStates.Nodes))
	for i, s := range query.WorkflowStates.Nodes {
		states[i] = AvailableWorkflowState{Name: s.Name, Team: s.Team.Name}
	}
	return states, nil
}

// WorkflowStateID returns the ID of the a workflow state for the given team.
// If no matching state is found, it provides debugging information about available teams and states.
func (l *LinearClient) WorkflowStateID(ctx context.Context, stateName, linearTeamName string) (string, error) {
	var query struct {
		WorkflowStates struct {
			Nodes []struct {
				Id string
			}
		} `graphql:"workflowStates(filter: { name: { eq: $name }, team: { name: { eq: $team } } })"`
	}

	variables := map[string]any{
		"name": graphql.String(stateName),
		"team": graphql.String(linearTeamName),
	}

	if err := l.client.Query(ctx, &query, variables); err != nil {
		return "", fmt.Errorf("query failed: %w", err)
	}

	if len(query.WorkflowStates.Nodes) == 0 {
		// Provide debugging information about available teams and states
		debugInfo := fmt.Sprintf("searched for state %q in team %q", stateName, linearTeamName)

		// Try to list available teams
		teams, err := l.ListTeams(ctx)
		if err == nil && len(teams) > 0 {
			teamNames := make([]string, len(teams))
			for i, t := range teams {
				teamNames[i] = fmt.Sprintf("%s (%s)", t.Name, t.Key)
			}
			debugInfo += fmt.Sprintf("; available teams: %s", strings.Join(teamNames, ", "))
		}

		// Try to list available workflow states for the team
		states, err := l.ListWorkflowStates(ctx, linearTeamName)
		if err == nil && len(states) > 0 {
			stateNames := make([]string, len(states))
			for i, s := range states {
				stateNames[i] = s.Name
			}
			debugInfo += fmt.Sprintf("; available states for team: %s", strings.Join(stateNames, ", "))
		} else if err == nil {
			debugInfo += "; no states found for team (team may not exist or may have been renamed)"
		}

		return "", fmt.Errorf("%w: %s", ErrNoWorkflowFound, debugInfo)
	}

	return query.WorkflowStates.Nodes[0].Id, nil
}

// IssueState returns the current state ID of the issue.
func (l *LinearClient) IssueState(ctx context.Context, issueID string) (string, error) {
	stateID, _, err := l.IssueStateDetails(ctx, issueID)
	return stateID, err
}

// IssueStateDetails returns the current state ID and name of the issue.
func (l *LinearClient) IssueStateDetails(ctx context.Context, issueID string) (string, string, error) {
	details, err := l.GetIssueDetails(ctx, issueID)
	if err != nil {
		return "", "", err
	}
	return details.StateID, details.StateName, nil
}

// IssueDetails contains state, team, and project information for an issue
type IssueDetails struct {
	ID          string
	StateID     string
	StateName   string
	TeamName    string
	ProjectName string
	Archived    bool
}

// GetIssueDetails returns state, team, project, and archive information for an issue.
func (l *LinearClient) GetIssueDetails(ctx context.Context, issueID string) (*IssueDetails, error) {
	var query struct {
		Issue struct {
			Id         string
			ArchivedAt *string
			State      struct {
				Id   string
				Name string
			}
			Team struct {
				Name string
			}
			Project struct {
				Name string
			}
		} `graphql:"issue(id: $id)"`
	}

	variables := map[string]any{
		"id": graphql.String(issueID),
	}

	if err := l.client.Query(ctx, &query, variables); err != nil {
		return nil, fmt.Errorf("query failed (issue ID: %v): %w", issueID, err)
	}
	if query.Issue.Id == "" {
		return nil, fmt.Errorf("query returned no issue UUID for %s", issueID)
	}

	return &IssueDetails{
		ID:          query.Issue.Id,
		StateID:     query.Issue.State.Id,
		StateName:   query.Issue.State.Name,
		TeamName:    query.Issue.Team.Name,
		ProjectName: query.Issue.Project.Name,
		Archived:    query.Issue.ArchivedAt != nil,
	}, nil
}

// IsIssueInState checks if an issue is in a specific state.
func (l *LinearClient) IsIssueInState(ctx context.Context, issueID string, stateID string) (bool, error) {
	currentState, err := l.IssueState(ctx, issueID)
	if err != nil {
		return false, fmt.Errorf("get issue state: %w", err)
	}

	return currentState == stateID, nil
}

// IsIssueInStateByName checks if an issue is in a state with the specified name.
func (l *LinearClient) IsIssueInStateByName(ctx context.Context, issueID string, stateName string) (bool, error) {
	_, currentStateName, err := l.IssueStateDetails(ctx, issueID)
	if err != nil {
		return false, fmt.Errorf("get issue state details: %w", err)
	}

	return currentStateName == stateName, nil
}

// MoveIssueToState moves the issue to the given state if it's not already there and if it's in the ready for release state.
// It also adds a comment to the issue about when it was first released and on which tag.
// For stable releases on already-released issues, it adds a "now available in stable" comment.
//
// isStable is classified from the release tag (see releaseIsStable in main.go): it is
// true for stable releases and for -patch.N backports (vCluster publishes patches like
// v0.28.2-patch.1 that are real releases), and false for -rc/-alpha/-beta/-dev/-pre/-next
// prereleases. It is the signal for whether to treat this as a shippable release.
// issueDetails should be pre-fetched via GetIssueDetails to avoid redundant API calls.
func (l *LinearClient) MoveIssueToState(ctx context.Context, dryRun bool, issueID string, issueDetails *IssueDetails, releasedStateID, readyForReleaseStateName, releaseTagName, releaseDate string, isStable bool) error {
	logger := l.logger

	alreadyReleased := issueDetails.StateID == releasedStateID
	inReadyForRelease := issueDetails.StateName == readyForReleaseStateName

	// releaseComment is the text posted at the end. Each acting branch sets it; the two
	// comment-without-move branches also run a tag-scoped dedup check first, because they
	// leave the issue in place and so would otherwise re-comment on every later sync (and
	// vcluster + vcluster-pro cut identical tags against the same Linear issue, DEVOPS-1006).
	var releaseComment string

	switch decideReleaseAction(issueID, alreadyReleased, isStable, inReadyForRelease) {
	case actionSkip:
		logger.Debug("Skipping issue", "issueID", issueID, "alreadyReleased", alreadyReleased, "isStable", isStable, "currentState", issueDetails.StateName)
		return nil

	case actionStableComment:
		// Already released on a stable release: add the "now available in stable" comment
		// once. Check for a comment scoped to this specific tag first to avoid duplicates.
		comments, err := l.ListIssueComments(ctx, issueDetails.ID)
		if err != nil {
			return fmt.Errorf("list issue comments: %w", err)
		}
		if hasReleaseComment(comments, stableReleaseCommentPrefix, releaseTagName) {
			logger.Debug("Issue already has stable release comment, skipping", "issueID", issueID)
			return nil
		}
		logger.Debug("Issue already released, adding stable release comment", "issueID", issueID)
		// Distinct wording from the "first released in" pattern used by linear-webhook-service.
		releaseComment = fmt.Sprintf("%s %v (released %v)", stableReleaseCommentPrefix, releaseTagName, releaseDate)

	case actionCommentOnly:
		// The issue's PRs shipped in this stable release but it is not in the ready-for-release
		// state, so do not move it. Post a status-neutral "Shipped in" comment once per tag so
		// the shipment is tracked without claiming the issue is done (DEVOPS-1099). There is no
		// state transition to make this idempotent, so the tag-scoped dedup check is required.
		comments, err := l.ListIssueComments(ctx, issueDetails.ID)
		if err != nil {
			return fmt.Errorf("list issue comments: %w", err)
		}
		if hasReleaseComment(comments, shippedCommentPrefix, releaseTagName) {
			logger.Debug("Issue already has shipped comment, skipping", "issueID", issueID)
			return nil
		}
		logger.Debug("Issue not ready for release, adding shipped comment", "issueID", issueID, "currentState", issueDetails.StateName)
		releaseComment = fmt.Sprintf("%s %v (released %v). This issue was not in %q, so its state was left unchanged. Move it to the released state once all of its work has shipped.", shippedCommentPrefix, releaseTagName, releaseDate, readyForReleaseStateName)

	case actionMoveToReleased:
		// Update issue state to Released
		if !dryRun {
			if err := l.updateIssueState(ctx, issueDetails.ID, releasedStateID); err != nil {
				return fmt.Errorf("update issue state: %w", err)
			}
		} else {
			logger.Info("Would update issue state", "issueID", issueID, "releasedStateID", releasedStateID)
		}
		logger.Info("Moved issue to desired state", "issueID", issueID, "stateID", releasedStateID)
		releaseComment = fmt.Sprintf("This issue was first released in %v on %v", releaseTagName, releaseDate)
	}

	if !dryRun {
		if err := l.createComment(ctx, issueDetails.ID, releaseComment); err != nil {
			return fmt.Errorf("create comment: %w", err)
		}
	} else {
		logger.Info("Would create comment on issue", "issueID", issueID, "comment", releaseComment)
	}

	return nil
}

// updateIssueState updates the state of the given issue.
func (l *LinearClient) updateIssueState(ctx context.Context, issueID, releasedStateID string) error {
	var mutation struct {
		IssueUpdate struct {
			Success bool
		} `graphql:"issueUpdate(input: { stateId: $stateID }, id: $issueID)"`
	}

	variables := map[string]any{
		"issueID": graphql.String(issueID),
		"stateID": graphql.String(releasedStateID),
	}

	if err := l.client.Mutate(ctx, &mutation, variables); err != nil {
		return fmt.Errorf("mutation failed: %w", err)
	}
	if !mutation.IssueUpdate.Success {
		return fmt.Errorf("mutation failed: issue update returned success=false for %s", issueID)
	}

	return nil
}

// stableReleaseCommentPrefix is the prefix used to identify stable release comments.
const stableReleaseCommentPrefix = "Now available in stable release"

// shippedCommentPrefix is the prefix used to identify the status-neutral "shipped in a
// release but not moved" comment posted for issues whose PRs shipped while the issue was
// not in the ready-for-release state (DEVOPS-1099).
const shippedCommentPrefix = "Shipped in"

// ListIssueComments returns the body text of all comments on the given issue.
// It paginates through all comments to avoid missing any beyond the default page size.
func (l *LinearClient) ListIssueComments(ctx context.Context, issueID string) ([]string, error) {
	var bodies []string
	var cursor *graphql.String

	for {
		var query struct {
			Issue struct {
				Comments struct {
					Nodes []struct {
						Body string
					}
					PageInfo struct {
						HasNextPage bool
						EndCursor   string
					}
				} `graphql:"comments(first: 100, after: $cursor)"`
			} `graphql:"issue(id: $id)"`
		}

		variables := map[string]any{
			"id":     graphql.String(issueID),
			"cursor": cursor,
		}

		if err := l.client.Query(ctx, &query, variables); err != nil {
			return nil, fmt.Errorf("query issue comments: %w", err)
		}

		for _, c := range query.Issue.Comments.Nodes {
			bodies = append(bodies, c.Body)
		}

		if !query.Issue.Comments.PageInfo.HasNextPage {
			break
		}
		endCursor := graphql.String(query.Issue.Comments.PageInfo.EndCursor)
		cursor = &endCursor
	}

	return bodies, nil
}

// hasReleaseComment reports whether any comment body starts with "<prefix> <releaseTag> (released ".
// It is used to make the release comments idempotent per tag, so a cherry-pick released in
// a later version still gets its own comment while a repeated sync of the same tag does not
// re-comment (vcluster and vcluster-pro cut identical tags against the same Linear issue).
//
// The trailing " (released " delimiter is required, not cosmetic: both release comment bodies
// place it immediately after the tag, and matching it prevents a shorter tag from falsely
// matching a longer one (e.g. releaseTag "v0.28.2" must NOT dedup against an existing
// "...v0.28.20 (released ..." comment, which would silently suppress the v0.28.2 comment).
func hasReleaseComment(comments []string, prefix, releaseTag string) bool {
	expected := fmt.Sprintf("%s %s (released ", prefix, releaseTag)
	for _, body := range comments {
		if strings.HasPrefix(body, expected) {
			return true
		}
	}
	return false
}

// hasStableReleaseComment checks whether a stable release comment for the specific release
// tag has already been posted. Scoped to the tag so cherry-picks in a later stable version
// still get their own comment.
func hasStableReleaseComment(comments []string, releaseTag string) bool {
	return hasReleaseComment(comments, stableReleaseCommentPrefix, releaseTag)
}

// createComment creates a comment on the given issue.
func (l *LinearClient) createComment(ctx context.Context, issueID, releaseComment string) error {
	var mutation struct {
		CommentCreate struct {
			Success bool
		} `graphql:"commentCreate(input: { issueId: $issueID, body: $body, doNotSubscribeToIssue: true })"`
	}

	variables := map[string]any{
		"issueID": graphql.String(issueID),
		"body":    graphql.String(releaseComment),
	}

	if err := l.client.Mutate(ctx, &mutation, variables); err != nil {
		return fmt.Errorf("mutation failed: %w", err)
	}
	if !mutation.CommentCreate.Success {
		return fmt.Errorf("mutation failed: comment create returned success=false for %s", issueID)
	}

	return nil
}
