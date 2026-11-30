package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"strings"

	"github.com/jamal/email-tools/internal/config"
	"github.com/jamal/email-tools/internal/pipeline"
	"github.com/jamal/email-tools/internal/todoist"
)

// runActions is `inbox actions`: the Operator's hand on the action items outside the
// TUI. Its state lives in actions.json beside the analysis (pipeline.ActionState).
//
//	inbox actions [--all]                 list open items (all with --all), one per line: id, status, subject, text
//	inbox actions done ID...              mark items done; an email id marks the email as a whole
//	inbox actions discard ID...           mark items as not to be done
//	inbox actions reopen ID...            make items open again
//	inbox actions uploaded ID [--task T]  record an upload made elsewhere, with the Todoist task id if known
//	inbox actions sync-todoist [--dry-run]
//	                                      mark every open item whose text is an active Todoist task as uploaded
func runActions(args []string) {
	root := config.ProjectRoot()
	config.Load(root) // .env, for TODOIST_API_TOKEN

	insights, err := pipeline.LoadInsightsManifest(root)
	if err != nil {
		fail("Error loading insights: %v", err)
	}
	state, err := pipeline.LoadActionState(root)
	if err != nil {
		fail("Error loading actions.json: %v", err)
	}

	verb := ""
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		verb, args = args[0], args[1:]
	}
	switch verb {
	case "":
		listActions(insights, state, args)
	case "done", "discard", "reopen", "uploaded":
		markActions(root, insights, state, verb, args)
	case "sync-todoist":
		syncTodoist(root, insights, state, args)
	default:
		fail("unknown actions command %q (list, done, discard, reopen, uploaded, sync-todoist)", verb)
	}
}

func listActions(insights *pipeline.InsightsManifest, state *pipeline.ActionState, args []string) {
	fs := flag.NewFlagSet("actions", flag.ExitOnError)
	all := fs.Bool("all", false, "include uploaded and done items")
	fs.Parse(args)
	if insights == nil {
		fmt.Println("No insights available. Run 'task inbox:analyze' first.")
		return
	}
	open, shown := 0, 0
	for _, ins := range insights.Insights {
		for _, item := range ins.ActionItems {
			rec := state.Record(ins.EmailID, item)
			if rec.Status == pipeline.ActionOpen {
				open++
			} else if !*all {
				continue
			}
			shown++
			fmt.Printf("%s  %-8s  %s\n          %s\n", rec.ID, rec.Status, ins.Subject, item)
		}
	}
	fmt.Printf("%d shown, %d open\n", shown, open)
}

func markActions(root string, insights *pipeline.InsightsManifest, state *pipeline.ActionState, verb string, args []string) {
	fs := flag.NewFlagSet(verb, flag.ExitOnError)
	task := fs.String("task", "", "the Todoist task id (uploaded only)")
	fs.Parse(args)
	ids := fs.Args()
	if len(ids) == 0 {
		fail("inbox actions %s needs at least one id", verb)
	}
	status := map[string]string{"done": pipeline.ActionDone, "discard": pipeline.ActionDiscarded, "reopen": pipeline.ActionOpen, "uploaded": pipeline.ActionUploaded}[verb]
	for _, id := range ids {
		emailID, text, ok := pipeline.FindActionItem(insights, id)
		if !ok {
			fail("no action item or email with id %q", id)
		}
		rec := state.Mark(emailID, text, status, *task)
		if text == "" {
			text = "(the whole email)"
		}
		fmt.Printf("%s  %s  %s\n", rec.ID, rec.Status, text)
	}
	if err := pipeline.SaveActionState(root, state); err != nil {
		fail("Error saving actions.json: %v", err)
	}
}

// syncTodoist reconciles with Todoist: an open item whose text is the content of an
// active task was uploaded before this state existed, and is recorded as such.
func syncTodoist(root string, insights *pipeline.InsightsManifest, state *pipeline.ActionState, args []string) {
	fs := flag.NewFlagSet("sync-todoist", flag.ExitOnError)
	dry := fs.Bool("dry-run", false, "report the matches without saving")
	fs.Parse(args)
	token := os.Getenv("TODOIST_API_TOKEN")
	if token == "" {
		fail("No TODOIST_API_TOKEN configured")
	}
	if insights == nil {
		fail("No insights available")
	}
	tasks, err := todoist.NewClient(token).ListTasks(context.Background())
	if err != nil {
		fail("Error listing Todoist tasks: %v", err)
	}
	byContent := map[string]todoist.TaskRef{}
	for _, t := range tasks {
		byContent[strings.TrimSpace(t.Content)] = t
	}
	matched := 0
	for _, ins := range insights.Insights {
		for _, item := range ins.ActionItems {
			if state.StatusOf(ins.EmailID, item) != pipeline.ActionOpen {
				continue
			}
			t, ok := byContent[strings.TrimSpace(item)]
			if !ok {
				continue
			}
			matched++
			fmt.Printf("%s  uploaded  task %s  %s\n", pipeline.ActionID(ins.EmailID, item), t.ID, item)
			if !*dry {
				state.Mark(ins.EmailID, item, pipeline.ActionUploaded, t.ID)
			}
		}
	}
	fmt.Printf("%d of %d Todoist tasks matched open items", matched, len(tasks))
	if *dry {
		fmt.Println(" (dry run, nothing saved)")
		return
	}
	fmt.Println()
	if matched > 0 {
		if err := pipeline.SaveActionState(root, state); err != nil {
			fail("Error saving actions.json: %v", err)
		}
	}
}

func fail(format string, args ...any) {
	fmt.Fprintf(os.Stderr, format+"\n", args...)
	os.Exit(1)
}
