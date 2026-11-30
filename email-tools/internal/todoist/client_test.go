package todoist

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestCreateTaskReturnsTheTaskID(t *testing.T) {
	var gotAuth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		if r.URL.Path != "/sync" {
			t.Errorf("path %s", r.URL.Path)
		}
		var cmds []syncCommand
		if err := json.Unmarshal([]byte(r.FormValue("commands")), &cmds); err != nil || len(cmds) != 1 {
			t.Fatalf("commands: %v %v", cmds, err)
		}
		json.NewEncoder(w).Encode(map[string]any{
			"sync_status":     map[string]string{cmds[0].UUID: "ok"},
			"temp_id_mapping": map[string]string{cmds[0].TempID: "task-123"},
		})
	}))
	defer srv.Close()
	c := NewClient("tok")
	c.baseURL = srv.URL
	id, err := c.CreateTask(context.Background(), Task{Content: "Pay the bill"})
	if err != nil || id != "task-123" {
		t.Errorf("id %q, err %v", id, err)
	}
	if gotAuth != "Bearer tok" {
		t.Errorf("auth %q", gotAuth)
	}
}

func TestParseSyncResponseReportsErrorsAndTolerates(t *testing.T) {
	if _, err := parseSyncResponse([]byte(`{"sync_status":{"u":"rate limited"}}`), "x"); err == nil {
		t.Error("a non-ok status is an error")
	}
	if id, err := parseSyncResponse([]byte(`not json`), "x"); err != nil || id != "" {
		t.Errorf("unreadable answer: id %q err %v, want neither", id, err)
	}
}

func TestListTasksFollowsPages(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/tasks" {
			t.Errorf("path %s", r.URL.Path)
		}
		switch r.URL.Query().Get("cursor") {
		case "":
			json.NewEncoder(w).Encode(map[string]any{"results": []TaskRef{{ID: "1", Content: "a"}}, "next_cursor": "p2"})
		case "p2":
			json.NewEncoder(w).Encode(map[string]any{"results": []TaskRef{{ID: "2", Content: "b"}}, "next_cursor": nil})
		default:
			t.Errorf("unexpected cursor %q", r.URL.Query().Get("cursor"))
		}
	}))
	defer srv.Close()
	c := NewClient("tok")
	c.baseURL = srv.URL
	tasks, err := c.ListTasks(context.Background())
	if err != nil || len(tasks) != 2 || tasks[1].ID != "2" {
		t.Errorf("tasks %+v err %v", tasks, err)
	}
}
