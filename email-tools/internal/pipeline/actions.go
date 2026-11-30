package pipeline

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"time"
)

// The states of an action item. An item with no record is open.
const (
	ActionOpen      = "open"
	ActionUploaded  = "uploaded"  // handed to Todoist; the task id says which task
	ActionDone      = "done"      // the Operator did it
	ActionDiscarded = "discarded" // the Operator will not do it, and it needs no task
)

// ActionState is the Operator's state over the analysis's action items, kept in
// actions.json beside insights.json. The analysis is derived output that a later run
// may rewrite; this file is the Operator's and survives it. Only items that are no
// longer open have a record: open is the absence of one.
type ActionState struct {
	Version   int                     `json:"version"`
	UpdatedAt time.Time               `json:"updated_at"`
	Items     map[string]ActionRecord `json:"items"`
}

// ActionRecord is one handled action item.
type ActionRecord struct {
	ID            string    `json:"id"`
	EmailID       string    `json:"email_id"`
	Text          string    `json:"text"`
	Status        string    `json:"status"`
	TodoistTaskID string    `json:"todoist_task_id,omitempty"`
	UpdatedAt     time.Time `json:"updated_at"`
}

// ActionID names an action item by the email it came from and its text, so the same
// item keeps its id across re-analysis as long as its text is unchanged. A rewritten
// item is a new item, and open again. The empty text names the email as a whole,
// for an email that needs action but lists no items.
func ActionID(emailID, text string) string {
	sum := sha256.Sum256([]byte(emailID + "\x00" + text))
	return hex.EncodeToString(sum[:8])
}

func actionsPath(root string) string {
	return filepath.Join(root, dataSubdir, "actions.json")
}

// LoadActionState reads actions.json. A missing file is an empty state, not an error.
func LoadActionState(root string) (*ActionState, error) {
	s := &ActionState{Version: 1, Items: map[string]ActionRecord{}}
	data, err := os.ReadFile(actionsPath(root))
	if os.IsNotExist(err) {
		return s, nil
	}
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(data, s); err != nil {
		return nil, err
	}
	if s.Items == nil {
		s.Items = map[string]ActionRecord{}
	}
	return s, nil
}

// SaveActionState atomically writes actions.json.
func SaveActionState(root string, s *ActionState) error {
	s.Version = 1
	s.UpdatedAt = time.Now()
	return atomicWriteJSON(actionsPath(root), s)
}

// Mark records an item as uploaded or done. Marking it open removes its record.
func (s *ActionState) Mark(emailID, text, status, todoistTaskID string) ActionRecord {
	id := ActionID(emailID, text)
	if status == ActionOpen {
		delete(s.Items, id)
		return ActionRecord{ID: id, EmailID: emailID, Text: text, Status: ActionOpen}
	}
	rec := ActionRecord{ID: id, EmailID: emailID, Text: text, Status: status, TodoistTaskID: todoistTaskID, UpdatedAt: time.Now()}
	if todoistTaskID == "" {
		rec.TodoistTaskID = s.Items[id].TodoistTaskID // keep the task we already know of
	}
	s.Items[id] = rec
	return rec
}

// Record is the item's record, or an open one when there is none.
func (s *ActionState) Record(emailID, text string) ActionRecord {
	id := ActionID(emailID, text)
	if rec, ok := s.Items[id]; ok {
		return rec
	}
	return ActionRecord{ID: id, EmailID: emailID, Text: text, Status: ActionOpen}
}

// StatusOf is the item's status: open unless recorded otherwise.
func (s *ActionState) StatusOf(emailID, text string) string {
	return s.Record(emailID, text).Status
}

// OpenItems are the email's action items that are still open, in the analysis's order.
func (s *ActionState) OpenItems(ins EmailInsight) []string {
	var out []string
	for _, item := range ins.ActionItems {
		if s.StatusOf(ins.EmailID, item) == ActionOpen {
			out = append(out, item)
		}
	}
	return out
}

// NeedsAction says whether the email still counts as needing action: its analysis says
// urgent or action_needed, and at least one of its action items is open. An email
// with no items listed counts until the email as a whole is marked done.
func (s *ActionState) NeedsAction(ins EmailInsight) bool {
	if ins.Urgency != "urgent" && ins.Urgency != "action_needed" {
		return false
	}
	if len(ins.ActionItems) == 0 {
		return s.StatusOf(ins.EmailID, "") == ActionOpen
	}
	return len(s.OpenItems(ins)) > 0
}

// FindActionItem resolves an id to the email and text it names, searching the
// analysis's items and then the emails themselves (the whole-email id).
func FindActionItem(ins *InsightsManifest, id string) (emailID, text string, ok bool) {
	if ins == nil {
		return "", "", false
	}
	for _, e := range ins.Insights {
		for _, item := range e.ActionItems {
			if ActionID(e.EmailID, item) == id {
				return e.EmailID, item, true
			}
		}
	}
	for _, e := range ins.Insights {
		if e.EmailID == id || ActionID(e.EmailID, "") == id {
			return e.EmailID, "", true
		}
	}
	return "", "", false
}
