package main

import (
	"testing"
	"time"

	"github.com/jamal/email-tools/internal/pipeline"
)

func TestFiguresFromBothCaches(t *testing.T) {
	now := time.Date(2026, 11, 26, 12, 0, 0, 0, time.UTC)
	dl := &pipeline.DownloadManifest{UpdatedAt: now.Add(-90 * time.Minute)}
	ins := &pipeline.InsightsManifest{
		UpdatedAt: pipeline.FlexTime{Time: now.Add(-time.Hour)},
		Insights: []pipeline.EmailInsight{
			{Urgency: "urgent"}, {Urgency: "action_needed"}, {Urgency: "fyi"}, {Urgency: "action_needed"},
		},
	}
	got := figures(dl, ins, nil, now)
	if len(got) != 2 {
		t.Fatalf("want 2 figures, got %d: %+v", len(got), got)
	}
	if got[0].Name != "action_needed" || got[0].Value != 3 || got[0].Unit != "emails" {
		t.Errorf("action_needed: %+v", got[0])
	}
	if got[0].AsOf != ins.UpdatedAt.Format(time.RFC3339) {
		t.Errorf("action_needed as_of = %q, want the insights' update time", got[0].AsOf)
	}
	if got[1].Name != "hours_since_download" || got[1].Value != 1.5 || got[1].Unit != "hours" {
		t.Errorf("hours_since_download: %+v", got[1])
	}
	if got[1].AsOf != now.Format(time.RFC3339) {
		t.Errorf("hours_since_download as_of = %q, want now", got[1].AsOf)
	}
}

func TestFiguresOmitWhatIsNotCached(t *testing.T) {
	now := time.Now()
	if got := figures(nil, nil, nil, now); len(got) != 0 {
		t.Errorf("no caches: want no figures, got %+v", got)
	}
	got := figures(&pipeline.DownloadManifest{UpdatedAt: now}, nil, nil, now)
	if len(got) != 1 || got[0].Name != "hours_since_download" || got[0].Value != 0 {
		t.Errorf("download only: %+v", got)
	}
}

func TestStatusReport(t *testing.T) {
	now := time.Date(2026, 11, 26, 12, 0, 0, 0, time.UTC)
	dl := &pipeline.DownloadManifest{
		UpdatedAt: now,
		Accounts:  []pipeline.AccountFetchStatus{{Name: "work", Count: 3, FetchedAt: now}, {Name: "home", Error: "token expired"}},
		Emails:    make([]pipeline.DownloadedEmail, 3),
	}
	ins := &pipeline.InsightsManifest{Analyzed: 2, ModelUsed: "claude", UpdatedAt: pipeline.FlexTime{Time: now}}
	s := status(dl, ins)
	if s.Download == nil || s.Download.TotalEmails != 3 || len(s.Download.Accounts) != 2 || s.Download.Accounts[1].Error != "token expired" {
		t.Errorf("download: %+v", s.Download)
	}
	if s.Analysis == nil || s.Analysis.Analyzed != 2 || s.Analysis.Total != 3 || s.Analysis.Model != "claude" {
		t.Errorf("analysis: %+v", s.Analysis)
	}
	if empty := status(nil, nil); empty.Download != nil || empty.Analysis != nil {
		t.Errorf("no caches: %+v", empty)
	}
}

func TestSelectInsights(t *testing.T) {
	all := []pipeline.EmailInsight{
		{Subject: "a", Urgency: "urgent"}, {Subject: "b", Urgency: "fyi"}, {Subject: "c", Urgency: "action_needed"}, {Subject: "d", Urgency: "urgent"},
	}
	if got := selectInsights(all, nil, "urgent", 0); len(got) != 2 || got[0].Subject != "a" || got[1].Subject != "d" {
		t.Errorf("urgent: %+v", got)
	}
	if got := selectInsights(all, nil, "", 3); len(got) != 3 {
		t.Errorf("limit 3: %+v", got)
	}
	if got := selectInsights(all, nil, "fyi", 10); len(got) != 1 || got[0].Subject != "b" {
		t.Errorf("fyi: %+v", got)
	}
}

// An email whose action items are all uploaded or done no longer counts, and
// list_insights shows which items are open and which were handled.
func TestHandledActionItemsLeaveTheFigure(t *testing.T) {
	now := time.Date(2026, 11, 29, 22, 0, 0, 0, time.UTC)
	ins := &pipeline.InsightsManifest{
		UpdatedAt: pipeline.FlexTime{Time: now.Add(-time.Hour)},
		Insights: []pipeline.EmailInsight{
			{EmailID: "m1", Subject: "mint", Urgency: "action_needed", ActionItems: []string{"pay", "turn on auto renew"}},
			{EmailID: "m2", Subject: "cloud", Urgency: "urgent", ActionItems: []string{"fix card"}},
			{EmailID: "m3", Subject: "promo", Urgency: "fyi", ActionItems: []string{"ignore"}},
		},
	}
	st := &pipeline.ActionState{Items: map[string]pipeline.ActionRecord{}}
	if got := figures(nil, ins, st, now); got[0].Value != 2 {
		t.Fatalf("nothing handled: want 2, got %+v", got[0])
	}
	st.Mark("m1", "pay", pipeline.ActionUploaded, "t1")
	if got := figures(nil, ins, st, now); got[0].Value != 2 {
		t.Errorf("one of two items handled: still 2, got %+v", got[0])
	}
	st.Mark("m1", "turn on auto renew", pipeline.ActionDone, "")
	st.UpdatedAt = now
	got := figures(nil, ins, st, now)
	if got[0].Value != 1 {
		t.Errorf("mint fully handled: want 1, got %+v", got[0])
	}
	if got[0].AsOf != now.Format(time.RFC3339) {
		t.Errorf("as_of = %q, want the later of the analysis and the state", got[0].AsOf)
	}

	views := selectInsights(ins.Insights, st, "action_needed", 0)
	if len(views) != 0 {
		t.Errorf("action_needed asks for emails still needing action; got %+v", views)
	}
	views = selectInsights(ins.Insights, st, "", 0)
	if len(views) != 3 || views[0].NeedsAction || len(views[0].ActionItems) != 0 || len(views[0].HandledActionItems) != 2 {
		t.Errorf("mint: %+v", views[0])
	}
	if views[0].HandledActionItems[0].TodoistTaskID != "t1" || views[0].HandledActionItems[1].Status != pipeline.ActionDone {
		t.Errorf("mint handled items: %+v", views[0].HandledActionItems)
	}
	if !views[1].NeedsAction || len(views[1].ActionItems) != 1 {
		t.Errorf("cloud: %+v", views[1])
	}
}
