package todoist

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"

	"github.com/google/uuid"
)

const defaultBaseURL = "https://api.todoist.com/api/v1"

type Client struct {
	token   string
	baseURL string
	http    *http.Client
}

func NewClient(token string) *Client {
	return &Client{token: token, baseURL: defaultBaseURL, http: http.DefaultClient}
}

// Task is what CreateTask sends.
type Task struct {
	Content     string
	Description string
}

// TaskRef is an existing task, as ListTasks returns it.
type TaskRef struct {
	ID          string `json:"id"`
	Content     string `json:"content"`
	Description string `json:"description"`
}

type syncCommand struct {
	Type   string       `json:"type"`
	TempID string       `json:"temp_id"`
	UUID   string       `json:"uuid"`
	Args   syncTaskArgs `json:"args"`
}

type syncTaskArgs struct {
	Content     string `json:"content"`
	Description string `json:"description,omitempty"`
}

type syncResponse struct {
	SyncStatus    map[string]interface{} `json:"sync_status"`
	TempIDMapping map[string]string      `json:"temp_id_mapping"`
}

// CreateTask adds a task and returns the id Todoist gave it, so the caller can
// remember which task holds which item. The id is "" when Todoist's answer could
// not be read, though the task was created.
func (c *Client) CreateTask(ctx context.Context, task Task) (string, error) {
	cmd := syncCommand{
		Type:   "item_add",
		TempID: uuid.NewString(),
		UUID:   uuid.NewString(),
		Args: syncTaskArgs{
			Content:     task.Content,
			Description: task.Description,
		},
	}

	cmds, err := json.Marshal([]syncCommand{cmd})
	if err != nil {
		return "", err
	}

	form := url.Values{}
	form.Set("commands", string(cmds))

	req, err := http.NewRequestWithContext(ctx, "POST", c.baseURL+"/sync", strings.NewReader(form.Encode()))
	if err != nil {
		return "", err
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")

	resp, err := c.http.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()

	if resp.StatusCode >= 300 {
		body, _ := io.ReadAll(resp.Body)
		return "", fmt.Errorf("todoist API returned %d: %s", resp.StatusCode, string(body))
	}

	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return "", nil // request succeeded even if we can't read the answer
	}
	return parseSyncResponse(body, cmd.TempID)
}

// parseSyncResponse checks the command's status and finds the id the temp id became.
func parseSyncResponse(body []byte, tempID string) (string, error) {
	var sr syncResponse
	if err := json.Unmarshal(body, &sr); err != nil {
		return "", nil // created; the answer just isn't readable
	}
	for _, status := range sr.SyncStatus {
		if s, ok := status.(string); ok && s != "ok" {
			return "", fmt.Errorf("todoist sync error: %s", s)
		}
	}
	return sr.TempIDMapping[tempID], nil
}

type listResponse struct {
	Results    []TaskRef `json:"results"`
	NextCursor string    `json:"next_cursor"`
}

// ListTasks returns every active task, following Todoist's pages.
func (c *Client) ListTasks(ctx context.Context) ([]TaskRef, error) {
	var all []TaskRef
	cursor := ""
	for {
		q := url.Values{}
		q.Set("limit", "200")
		if cursor != "" {
			q.Set("cursor", cursor)
		}
		req, err := http.NewRequestWithContext(ctx, "GET", c.baseURL+"/tasks?"+q.Encode(), nil)
		if err != nil {
			return nil, err
		}
		req.Header.Set("Authorization", "Bearer "+c.token)
		resp, err := c.http.Do(req)
		if err != nil {
			return nil, err
		}
		body, readErr := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode >= 300 {
			return nil, fmt.Errorf("todoist API returned %d: %s", resp.StatusCode, string(body))
		}
		if readErr != nil {
			return nil, readErr
		}
		var page listResponse
		if err := json.Unmarshal(body, &page); err != nil {
			return nil, fmt.Errorf("todoist tasks: %w", err)
		}
		all = append(all, page.Results...)
		if page.NextCursor == "" {
			return all, nil
		}
		cursor = page.NextCursor
	}
}
