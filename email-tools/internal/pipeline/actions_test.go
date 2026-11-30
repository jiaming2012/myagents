package pipeline

import (
	"testing"
)

func TestActionIDIsStableAndTextSensitive(t *testing.T) {
	a := ActionID("m1", "Pay the bill")
	if a != ActionID("m1", "Pay the bill") {
		t.Error("the same email and text must give the same id")
	}
	if a == ActionID("m1", "Pay the bill now") || a == ActionID("m2", "Pay the bill") {
		t.Error("a different text or email must give a different id")
	}
	if len(a) != 16 {
		t.Errorf("id %q: want 16 hex chars", a)
	}
}

func TestMarkStatusAndReopen(t *testing.T) {
	s := &ActionState{Items: map[string]ActionRecord{}}
	if got := s.StatusOf("m1", "x"); got != ActionOpen {
		t.Errorf("unrecorded item: status %q, want open", got)
	}
	s.Mark("m1", "x", ActionUploaded, "task-9")
	if rec := s.Record("m1", "x"); rec.Status != ActionUploaded || rec.TodoistTaskID != "task-9" {
		t.Errorf("after upload: %+v", rec)
	}
	s.Mark("m1", "x", ActionDone, "")
	if rec := s.Record("m1", "x"); rec.Status != ActionDone || rec.TodoistTaskID != "task-9" {
		t.Errorf("done keeps the task id: %+v", rec)
	}
	s.Mark("m1", "x", ActionOpen, "")
	if got := s.StatusOf("m1", "x"); got != ActionOpen || len(s.Items) != 0 {
		t.Errorf("reopened: status %q, %d records", got, len(s.Items))
	}
}

func TestNeedsActionAndOpenItems(t *testing.T) {
	s := &ActionState{Items: map[string]ActionRecord{}}
	two := EmailInsight{EmailID: "m1", Urgency: "action_needed", ActionItems: []string{"a", "b"}}
	fyi := EmailInsight{EmailID: "m2", Urgency: "fyi", ActionItems: []string{"a"}}
	none := EmailInsight{EmailID: "m3", Urgency: "urgent"}

	if !s.NeedsAction(two) || s.NeedsAction(fyi) || !s.NeedsAction(none) {
		t.Error("fresh state: action emails need action, fyi never does")
	}
	s.Mark("m1", "a", ActionUploaded, "t1")
	if !s.NeedsAction(two) || len(s.OpenItems(two)) != 1 || s.OpenItems(two)[0] != "b" {
		t.Errorf("one of two handled: still needs action, open=%v", s.OpenItems(two))
	}
	s.Mark("m1", "b", ActionDone, "")
	if s.NeedsAction(two) || len(s.OpenItems(two)) != 0 {
		t.Error("both handled: no longer needs action")
	}
	s.Mark("m3", "", ActionDone, "")
	if s.NeedsAction(none) {
		t.Error("an email without items is cleared by marking the email done")
	}
}

func TestActionStateRoundTrip(t *testing.T) {
	root := t.TempDir()
	s, err := LoadActionState(root)
	if err != nil || s == nil || len(s.Items) != 0 {
		t.Fatalf("missing file: want empty state, got %+v, %v", s, err)
	}
	s.Mark("m1", "x", ActionUploaded, "t1")
	if err := SaveActionState(root, s); err != nil {
		t.Fatal(err)
	}
	back, err := LoadActionState(root)
	if err != nil {
		t.Fatal(err)
	}
	if rec := back.Record("m1", "x"); rec.Status != ActionUploaded || rec.TodoistTaskID != "t1" || rec.EmailID != "m1" {
		t.Errorf("reloaded: %+v", rec)
	}
}

func TestFindActionItem(t *testing.T) {
	ins := &InsightsManifest{Insights: []EmailInsight{
		{EmailID: "m1", ActionItems: []string{"a", "b"}},
		{EmailID: "m2"},
	}}
	if e, txt, ok := FindActionItem(ins, ActionID("m1", "b")); !ok || e != "m1" || txt != "b" {
		t.Errorf("item id: %q %q %v", e, txt, ok)
	}
	if e, txt, ok := FindActionItem(ins, "m2"); !ok || e != "m2" || txt != "" {
		t.Errorf("email id: %q %q %v", e, txt, ok)
	}
	if _, _, ok := FindActionItem(ins, "nope"); ok {
		t.Error("unknown id must not resolve")
	}
	if _, _, ok := FindActionItem(nil, "m2"); ok {
		t.Error("no analysis: nothing resolves")
	}
}
