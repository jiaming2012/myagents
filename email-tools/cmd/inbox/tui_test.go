package main

import (
	"testing"

	tea "github.com/charmbracelet/bubbletea"

	"github.com/jamal/email-tools/internal/pipeline"
)

func testModel(t *testing.T) (model, string) {
	t.Helper()
	root := t.TempDir()
	accounts := []acctData{{name: "Finance", insights: []pipeline.EmailInsight{
		{EmailID: "m1", Subject: "mint", Urgency: "action_needed", ActionItems: []string{"pay", "auto renew"}},
		{EmailID: "m2", Subject: "cloud", Urgency: "urgent", ActionItems: []string{"fix card"}},
		{EmailID: "m3", Subject: "pricing", Urgency: "fyi", ActionItems: []string{"read the pricing page"}},
	}}}
	state, _ := pipeline.LoadActionState(root)
	return newModel(accounts, nil, root, state), root
}

func TestUploadsArePersistedAndNotRepeated(t *testing.T) {
	m, root := testModel(t)
	if len(m.actionItems) != 4 || m.actionItems[0].selected || m.actionItems[0].handled() {
		t.Fatalf("fresh items are open and unselected: %+v", m.actionItems)
	}
	if m.actionItems[3].urgency != "fyi" || m.actionItems[0].urgency != "action_needed" {
		t.Errorf("items carry their email's urgency: %+v", m.actionItems)
	}
	next, _ := m.Update(uploadResultMsg{results: []uploadResult{{idx: 0, taskID: "t1"}, {idx: 2, taskID: "t3"}}})
	m = next.(model)
	if m.actionItems[0].status != pipeline.ActionUploaded || m.actionItems[0].selected || m.actionItems[1].status != pipeline.ActionOpen {
		t.Errorf("after upload: %+v", m.actionItems)
	}

	// A fresh TUI over the same root sees the uploads; nothing is selected either way.
	state, err := pipeline.LoadActionState(root)
	if err != nil {
		t.Fatal(err)
	}
	if rec := state.Record("m2", "fix card"); rec.Status != pipeline.ActionUploaded || rec.TodoistTaskID != "t3" {
		t.Errorf("saved: %+v", rec)
	}
	again := newModel(m.accounts, nil, root, state)
	if again.actionItems[0].selected || again.actionItems[1].selected || again.actionItems[2].selected {
		t.Errorf("reloaded selection: %+v", again.actionItems)
	}
	if again.actionItems[0].status != pipeline.ActionUploaded || again.actionItems[1].status != pipeline.ActionOpen {
		t.Errorf("reloaded status: %+v", again.actionItems)
	}
	if !again.state.NeedsAction(again.all[0]) || again.state.NeedsAction(again.all[1]) {
		t.Error("mint still has an open item; cloud is fully handled")
	}
}

func TestDXAndOSetTheStateOutright(t *testing.T) {
	m, root := testModel(t)
	m.actionView = true
	m.actionCursor = 1
	press := func(k string) {
		next, _ := m.Update(tea.KeyMsg{Type: tea.KeyRunes, Runes: []rune(k)})
		m = next.(model)
	}
	press("d")
	if m.actionItems[1].status != pipeline.ActionDone || m.actionItems[1].selected {
		t.Errorf("after d: %+v", m.actionItems[1])
	}
	state, _ := pipeline.LoadActionState(root)
	if state.StatusOf("m1", "auto renew") != pipeline.ActionDone {
		t.Error("d must save")
	}
	press("d")
	if m.actionItems[1].status != pipeline.ActionDone {
		t.Errorf("d again stays done, never reopens: %+v", m.actionItems[1])
	}

	// x discards: handled, so it leaves the figure, but recorded as not done.
	press("x")
	if m.actionItems[1].status != pipeline.ActionDiscarded || m.actionItems[1].selected {
		t.Errorf("after x: %+v", m.actionItems[1])
	}
	state, _ = pipeline.LoadActionState(root)
	if state.StatusOf("m1", "auto renew") != pipeline.ActionDiscarded || !state.NeedsAction(m.all[0]) {
		t.Errorf("discarded is saved and distinct from done; mint still has 'pay' open: %+v", state.Items)
	}

	// o is the only way back to open, and it leaves no record.
	press("o")
	if m.actionItems[1].status != pipeline.ActionOpen || m.actionItems[1].selected {
		t.Errorf("after o: open and unselected: %+v", m.actionItems[1])
	}
	state, _ = pipeline.LoadActionState(root)
	if len(state.Items) != 0 {
		t.Errorf("reopened item must leave no record: %+v", state.Items)
	}

	// d on an uploaded item marks it done and keeps the task id.
	m.actionCursor = 0
	next, _ := m.Update(uploadResultMsg{results: []uploadResult{{idx: 0, taskID: "t1"}}})
	m = next.(model)
	press("d")
	state, _ = pipeline.LoadActionState(root)
	if rec := state.Record("m1", "pay"); rec.Status != pipeline.ActionDone || rec.TodoistTaskID != "t1" {
		t.Errorf("uploaded then done: %+v", rec)
	}
}
