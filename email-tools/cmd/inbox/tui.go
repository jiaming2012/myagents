package main

import (
	"context"
	"fmt"
	"sort"
	"strings"
	"time"

	tea "github.com/charmbracelet/bubbletea"
	"github.com/charmbracelet/lipgloss"

	"github.com/jamal/email-tools/internal/pipeline"
	"github.com/jamal/email-tools/internal/todoist"
)

var (
	activeTab = lipgloss.NewStyle().Bold(true).Foreground(lipgloss.Color("10"))
	dimStyle  = lipgloss.NewStyle().Foreground(lipgloss.Color("8"))
	fromStyle = lipgloss.NewStyle().Foreground(lipgloss.Color("14"))
	acctStyle = lipgloss.NewStyle().Foreground(lipgloss.Color("13"))
	helpStyle = lipgloss.NewStyle().Foreground(lipgloss.Color("8"))

	urgentStyle  = lipgloss.NewStyle().Bold(true).Foreground(lipgloss.Color("9"))
	actionStyle  = lipgloss.NewStyle().Bold(true).Foreground(lipgloss.Color("11"))
	fyiStyle     = lipgloss.NewStyle().Foreground(lipgloss.Color("12"))
	topicStyle   = lipgloss.NewStyle().Bold(true).Foreground(lipgloss.Color("5"))
	summaryStyle = lipgloss.NewStyle().Foreground(lipgloss.Color("7"))
)

// --- data types ---

type acctData struct {
	name     string
	insights []pipeline.EmailInsight
}

type categoryTab struct {
	topic string
	items []pipeline.EmailInsight
	count int
}

type displayItem struct {
	isHeader bool
	label    string
	count    int
	item     pipeline.EmailInsight
}

type actionItem struct {
	emailID  string
	id       string
	text     string
	subject  string
	from     string
	topic    string
	urgency  string // the email's urgency; an item on an fyi email is never in Clearspan's figure
	selected bool
	status   string // pipeline.ActionOpen, ActionUploaded, ActionDone or ActionDiscarded
}

// handled says the item is no longer open: uploaded to Todoist or done.
func (ai actionItem) handled() bool { return ai.status != pipeline.ActionOpen }

// --- model ---

type model struct {
	accounts   []acctData
	all        []pipeline.EmailInsight // all insights
	acctIdx    int                     // -1 = All, 0..n = specific account
	categories []categoryTab
	catIdx     int
	allGrouped bool // true = group by topic in All tab
	hideFYI    bool // true = hide FYI urgency emails
	cursor     int
	offset     int
	height     int
	width      int
	quitting   bool
	items      []displayItem

	// Action items view
	actionView     bool
	actionItems    []actionItem
	actionCursor   int
	actionOffset   int
	confirming     bool // waiting for y/n to upload
	quitConfirming bool // waiting for y/n to quit
	statusMsg      string
	todoistClient  *todoist.Client

	// The Operator's state over the action items, saved to actions.json under root
	// whenever it changes (an upload, d).
	root  string
	state *pipeline.ActionState
}

func newModel(accounts []acctData, tc *todoist.Client, root string, state *pipeline.ActionState) model {
	if state == nil {
		state = &pipeline.ActionState{Items: map[string]pipeline.ActionRecord{}}
	}
	m := model{
		accounts:      accounts,
		acctIdx:       -1,
		hideFYI:       true,
		height:        24,
		width:         80,
		todoistClient: tc,
		root:          root,
		state:         state,
	}

	for _, acct := range accounts {
		m.all = append(m.all, acct.insights...)
	}

	m.rebuildCategories()
	m.buildActionItems()
	return m
}

func (m *model) buildActionItems() {
	m.actionItems = nil
	for _, ins := range m.all {
		for _, item := range ins.ActionItems {
			rec := m.state.Record(ins.EmailID, item)
			m.actionItems = append(m.actionItems, actionItem{
				emailID:  ins.EmailID,
				id:       rec.ID,
				text:     item,
				subject:  ins.Subject,
				from:     ins.From,
				topic:    ins.Topic,
				urgency:  ins.Urgency,
				selected: false, // the Operator picks what to upload; nothing is picked for them
				status:   rec.Status,
			})
		}
	}
}

func (m *model) rebuildCategories() {
	var filtered []pipeline.EmailInsight
	for _, ins := range m.all {
		if m.acctIdx != -1 && ins.AccountName != m.accounts[m.acctIdx].name {
			continue
		}
		if m.hideFYI && ins.Urgency == "fyi" {
			continue
		}
		filtered = append(filtered, ins)
	}

	byTopic := make(map[string][]pipeline.EmailInsight)
	for _, ins := range filtered {
		byTopic[ins.Topic] = append(byTopic[ins.Topic], ins)
	}

	// "All" category first
	m.categories = []categoryTab{{
		topic: "All",
		items: filtered,
		count: len(filtered),
	}}

	// Sort topics by count descending
	type topicCount struct {
		topic string
		count int
	}
	var topics []topicCount
	for t, items := range byTopic {
		topics = append(topics, topicCount{t, len(items)})
	}
	sort.Slice(topics, func(i, j int) bool {
		return topics[i].count > topics[j].count
	})

	for _, tc := range topics {
		m.categories = append(m.categories, categoryTab{
			topic: tc.topic,
			items: byTopic[tc.topic],
			count: tc.count,
		})
	}

	if m.catIdx >= len(m.categories) {
		m.catIdx = 0
	}
	m.cursor = 0
	m.offset = 0
	m.items = m.buildItems()
}

func (m model) Init() tea.Cmd { return nil }

func (m model) buildItems() []displayItem {
	if len(m.categories) == 0 {
		return nil
	}

	cat := m.categories[m.catIdx]

	// "All" tab with grouping
	if cat.topic == "All" && m.allGrouped {
		byTopic := make(map[string][]pipeline.EmailInsight)
		for _, ins := range cat.items {
			byTopic[ins.Topic] = append(byTopic[ins.Topic], ins)
		}

		var display []displayItem
		for _, tab := range m.categories[1:] {
			items, ok := byTopic[tab.topic]
			if !ok {
				continue
			}
			sort.Slice(items, func(i, j int) bool {
				return items[i].Date.After(items[j].Date.Time)
			})
			display = append(display, displayItem{
				isHeader: true,
				label:    tab.topic,
				count:    len(items),
			})
			for _, ins := range items {
				display = append(display, displayItem{item: ins})
			}
		}
		return display
	}

	// Flat list sorted by timestamp
	items := make([]pipeline.EmailInsight, len(cat.items))
	copy(items, cat.items)
	sort.Slice(items, func(i, j int) bool {
		return items[i].Date.After(items[j].Date.Time)
	})

	var display []displayItem
	for _, ins := range items {
		display = append(display, displayItem{item: ins})
	}
	return display
}

func (m model) navigableLen() int {
	n := 0
	for _, item := range m.items {
		if !item.isHeader {
			n++
		}
	}
	return n
}

func (m model) cursorToItemIdx(cursor int) int {
	n := 0
	for i, item := range m.items {
		if !item.isHeader {
			if n == cursor {
				return i
			}
			n++
		}
	}
	return len(m.items) - 1
}

// uploadResult is one item that reached Todoist, and the task it became.
type uploadResult struct {
	idx    int
	taskID string
}

// uploadResultMsg is sent after the Todoist upload goroutine completes. The results
// are the items that were created before any error.
type uploadResultMsg struct {
	results []uploadResult
	err     error
}

// applyUploads records each uploaded item in the state and saves it, so the upload
// survives quitting and is never repeated.
func (m *model) applyUploads(results []uploadResult) error {
	for _, r := range results {
		ai := &m.actionItems[r.idx]
		ai.status = pipeline.ActionUploaded
		ai.selected = false
		m.state.Mark(ai.emailID, ai.text, pipeline.ActionUploaded, r.taskID)
	}
	if len(results) == 0 {
		return nil
	}
	return pipeline.SaveActionState(m.root, m.state)
}

// setStatus gives an item the status (done, discarded or open again) whatever it
// was, and saves. An uploaded item marked done keeps its Todoist task id.
func (m *model) setStatus(idx int, status string) error {
	ai := &m.actionItems[idx]
	ai.status = status
	ai.selected = false
	m.state.Mark(ai.emailID, ai.text, ai.status, "")
	return pipeline.SaveActionState(m.root, m.state)
}

func (m model) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch msg := msg.(type) {
	case uploadResultMsg:
		saveErr := m.applyUploads(msg.results)
		switch {
		case msg.err != nil:
			m.statusMsg = fmt.Sprintf("Uploaded %d, then failed: %v", len(msg.results), msg.err)
		case saveErr != nil:
			m.statusMsg = fmt.Sprintf("Uploaded %d tasks to Todoist but could not save actions.json: %v", len(msg.results), saveErr)
		default:
			m.statusMsg = fmt.Sprintf("Uploaded %d tasks to Todoist", len(msg.results))
		}
		m.confirming = false
		return m, nil

	case tea.WindowSizeMsg:
		m.height = msg.Height
		m.width = msg.Width

	case tea.KeyMsg:
		// Quit confirmation dialog (takes precedence — applies in both views)
		if m.quitConfirming {
			switch msg.String() {
			case "y":
				m.quitting = true
				return m, tea.Quit
			case "n", "esc":
				m.quitConfirming = false
				m.statusMsg = ""
			}
			return m, nil
		}

		// Upload confirmation dialog
		if m.confirming {
			switch msg.String() {
			case "y":
				m.statusMsg = "Uploading..."
				return m, m.uploadToTodoist()
			case "n", "esc":
				m.confirming = false
				m.statusMsg = ""
			}
			return m, nil
		}

		// Action items view
		if m.actionView {
			return m.updateActionView(msg)
		}

		// Email view
		switch msg.String() {
		case "q", "ctrl+c", "esc":
			m.quitConfirming = true
			m.statusMsg = "Quit? (y/n)"
			return m, nil

		case "up", "k":
			if m.cursor > 0 {
				m.cursor--
				m.adjustScroll()
			}

		case "down", "j":
			if m.cursor < m.navigableLen()-1 {
				m.cursor++
				m.adjustScroll()
			}

		case "tab":
			if len(m.categories) > 1 {
				m.catIdx = (m.catIdx + 1) % len(m.categories)
				m.cursor = 0
				m.offset = 0
				m.items = m.buildItems()
			}

		case "shift+tab":
			if len(m.categories) > 1 {
				m.catIdx = (m.catIdx - 1 + len(m.categories)) % len(m.categories)
				m.cursor = 0
				m.offset = 0
				m.items = m.buildItems()
			}

		case "g":
			if len(m.categories) > 0 && m.categories[m.catIdx].topic == "All" {
				m.allGrouped = !m.allGrouped
				m.cursor = 0
				m.offset = 0
				m.items = m.buildItems()
			}

		case "f":
			m.hideFYI = !m.hideFYI
			m.rebuildCategories()

		case "t":
			if len(m.actionItems) > 0 {
				m.actionView = true
				m.actionCursor = 0
				m.actionOffset = 0
				m.statusMsg = ""
			}

		case "right", "l":
			m.acctIdx++
			if m.acctIdx >= len(m.accounts) {
				m.acctIdx = -1
			}
			m.rebuildCategories()

		case "left", "h":
			m.acctIdx--
			if m.acctIdx < -1 {
				m.acctIdx = len(m.accounts) - 1
			}
			m.rebuildCategories()
		}
	}
	return m, nil
}

func (m model) updateActionView(msg tea.KeyMsg) (tea.Model, tea.Cmd) {
	switch msg.String() {
	case "q", "ctrl+c":
		m.quitConfirming = true
		m.statusMsg = "Quit? (y/n)"
		return m, nil

	case "esc":
		m.actionView = false
		m.statusMsg = ""

	case "up", "k":
		if m.actionCursor > 0 {
			m.actionCursor--
			m.adjustActionScroll()
		}

	case "down", "j":
		if m.actionCursor < len(m.actionItems)-1 {
			m.actionCursor++
			m.adjustActionScroll()
		}

	case " ":
		if m.actionCursor < len(m.actionItems) {
			m.actionItems[m.actionCursor].selected = !m.actionItems[m.actionCursor].selected
		}

	case "a":
		// Toggle all: if all selected, deselect all; otherwise select all
		allSelected := true
		for _, ai := range m.actionItems {
			if !ai.selected && !ai.handled() {
				allSelected = false
				break
			}
		}
		for i := range m.actionItems {
			if !m.actionItems[i].handled() {
				m.actionItems[i].selected = !allSelected
			}
		}

	case "d", "x", "o":
		if m.actionCursor < len(m.actionItems) {
			status, said := pipeline.ActionDone, "Marked done"
			switch msg.String() {
			case "x":
				status, said = pipeline.ActionDiscarded, "Discarded"
			case "o":
				status, said = pipeline.ActionOpen, "Reopened"
			}
			if err := m.setStatus(m.actionCursor, status); err != nil {
				m.statusMsg = fmt.Sprintf("Could not save actions.json: %v", err)
			} else {
				m.statusMsg = said
			}
		}

	case "u":
		if m.todoistClient == nil {
			m.statusMsg = "No TODOIST_API_TOKEN configured"
			break
		}
		selected := 0
		for _, ai := range m.actionItems {
			if ai.selected && !ai.handled() {
				selected++
			}
		}
		if selected == 0 {
			m.statusMsg = "No items selected"
			break
		}
		m.confirming = true
		m.statusMsg = fmt.Sprintf("Upload %d items to Todoist? (y/n)", selected)
	}
	return m, nil
}

func (m *model) uploadToTodoist() tea.Cmd {
	// Collect items to upload
	type uploadItem struct {
		idx  int
		text string
		desc string
	}
	var items []uploadItem
	for i, ai := range m.actionItems {
		if ai.selected && !ai.handled() {
			items = append(items, uploadItem{
				idx:  i,
				text: ai.text,
				desc: fmt.Sprintf("From: %s\nRe: %s", ai.from, ai.subject),
			})
		}
	}

	client := m.todoistClient
	return func() tea.Msg {
		ctx := context.Background()
		var results []uploadResult
		for _, item := range items {
			taskID, err := client.CreateTask(ctx, todoist.Task{
				Content:     item.text,
				Description: item.desc,
			})
			if err != nil {
				return uploadResultMsg{results: results, err: err}
			}
			results = append(results, uploadResult{idx: item.idx, taskID: taskID})
		}
		return uploadResultMsg{results: results}
	}
}

func (m *model) adjustActionScroll() {
	if m.actionCursor < m.actionOffset {
		m.actionOffset = m.actionCursor
		return
	}
	visibleItems := (m.height - 8) / 2
	if visibleItems < 1 {
		visibleItems = 1
	}
	if m.actionCursor >= m.actionOffset+visibleItems {
		m.actionOffset = m.actionCursor - visibleItems + 1
	}
}

func (m *model) adjustScroll() {
	itemIdx := m.cursorToItemIdx(m.cursor)
	if itemIdx < m.offset {
		m.offset = itemIdx
		if m.offset > 0 && m.items[m.offset-1].isHeader {
			m.offset--
		}
	}
	lines := 0
	visible := m.height - 10
	for i := m.offset; i < len(m.items); i++ {
		if m.items[i].isHeader {
			lines += 2
		} else {
			lines += 3
		}
		if i > itemIdx && lines > visible {
			break
		}
	}
	if lines > visible {
		m.offset = itemIdx
		if m.offset > 0 && m.items[m.offset-1].isHeader {
			m.offset--
		}
	}
}

func (m model) View() string {
	if m.quitting {
		return ""
	}

	if m.actionView {
		return m.viewActionItems()
	}

	var b strings.Builder

	// === Row 1: Account tabs ===
	var acctTabs []string
	allCount := len(m.all)
	if m.acctIdx == -1 {
		acctTabs = append(acctTabs, activeTab.Render(fmt.Sprintf("[All (%d)]", allCount)))
	} else {
		acctTabs = append(acctTabs, dimStyle.Render(fmt.Sprintf(" All (%d) ", allCount)))
	}
	for i, a := range m.accounts {
		label := fmt.Sprintf("%s (%d)", a.name, len(a.insights))
		if i == m.acctIdx {
			acctTabs = append(acctTabs, activeTab.Render("["+label+"]"))
		} else {
			acctTabs = append(acctTabs, dimStyle.Render(" "+label+" "))
		}
	}
	b.WriteString(strings.Join(acctTabs, " ") + "\n")

	// === Row 2: Category tabs ===
	if len(m.categories) == 0 {
		b.WriteString("\n  No emails for this filter.\n")
		b.WriteString("\n\n")
		b.WriteString(m.renderHelp())
		return b.String()
	}

	var catTabs []string
	for i, cat := range m.categories {
		label := fmt.Sprintf("%s (%d)", cat.topic, cat.count)
		if i == m.catIdx {
			catTabs = append(catTabs, activeTab.Render("["+label+"]"))
		} else {
			catTabs = append(catTabs, dimStyle.Render(" "+label+" "))
		}
	}
	b.WriteString(strings.Join(catTabs, " ") + "\n\n")

	// === Email list ===
	lines := 0
	maxLines := m.height - 10
	navIdx := 0

	for i, item := range m.items {
		if i < m.offset {
			if !item.isHeader {
				navIdx++
			}
			continue
		}

		if item.isHeader {
			if lines+2 > maxLines {
				break
			}
			b.WriteString(topicStyle.Render(fmt.Sprintf("  === %s (%d) ===", item.label, item.count)))
			b.WriteString("\n\n")
			lines += 2
		} else {
			if lines+4 > maxLines {
				break
			}

			ins := item.item
			cursor := "  "
			if navIdx == m.cursor {
				cursor = "> "
			}

			unreadMark := " "
			if ins.Unread {
				unreadMark = "●"
			}

			urgTag := urgencyTag(ins.Urgency)
			if urgTag != "" && !m.state.NeedsAction(ins) && ins.Urgency != "fyi" {
				urgTag = dimStyle.Render("[DONE]")
			}

			subj := ins.Subject
			maxSubj := m.width - 30
			if maxSubj < 30 {
				maxSubj = 30
			}
			if len(subj) > maxSubj {
				subj = subj[:maxSubj-3] + "..."
			}

			age := formatAge(time.Since(ins.Date.Time))

			if navIdx == m.cursor {
				b.WriteString(activeTab.Render(cursor) + fmt.Sprintf("%s %s %q  %s\n", unreadMark, urgTag, subj, dimStyle.Render(age+" ago")))
			} else {
				b.WriteString(fmt.Sprintf("%s%s %s %q  %s\n", cursor, unreadMark, urgTag, subj, dimStyle.Render(age+" ago")))
			}
			b.WriteString(fmt.Sprintf("      %s — %s\n", fromStyle.Render(ins.From), acctStyle.Render(ins.AccountName)))

			// Show AI summary instead of snippet
			summary := ins.Summary
			if summary == "" {
				summary = ins.Snippet
			}
			maxSnip := m.width - 10
			if maxSnip < 40 {
				maxSnip = 40
			}
			if len(summary) > maxSnip {
				summary = summary[:maxSnip-3] + "..."
			}
			b.WriteString(fmt.Sprintf("      %s\n", summaryStyle.Render(summary)))

			lines += 3
			navIdx++
		}
	}

	// Detail pane for selected email
	if m.navigableLen() > 0 {
		idx := m.cursorToItemIdx(m.cursor)
		if idx < len(m.items) && !m.items[idx].isHeader {
			ins := m.items[idx].item
			if ins.WhyImportant != "" {
				b.WriteString("\n")
				b.WriteString(dimStyle.Render("  Why: ") + ins.WhyImportant + "\n")
			}
			if len(ins.ActionItems) > 0 {
				b.WriteString(actionStyle.Render("  Action items:") + "\n")
				for _, item := range ins.ActionItems {
					switch m.state.StatusOf(ins.EmailID, item) {
					case pipeline.ActionOpen:
						b.WriteString("    → " + item + "\n")
					case pipeline.ActionUploaded:
						b.WriteString(dimStyle.Render("    ↑ "+item+" (in Todoist)") + "\n")
					case pipeline.ActionDiscarded:
						b.WriteString(dimStyle.Render("    – "+item+" (discarded)") + "\n")
					default:
						b.WriteString(dimStyle.Render("    ✓ "+item+" (done)") + "\n")
					}
				}
			}
		}
	}

	// Scroll indicator
	total := m.navigableLen()
	if total > 0 {
		b.WriteString(dimStyle.Render(fmt.Sprintf("\n  %d of %d", m.cursor+1, total)))
	}

	if m.quitConfirming {
		b.WriteString("\n\n")
		b.WriteString(actionStyle.Render("  " + m.statusMsg))
	}

	b.WriteString("\n\n")
	b.WriteString(m.renderHelp())

	return b.String()
}

func urgencyTag(urgency string) string {
	switch urgency {
	case "urgent":
		return urgentStyle.Render("[URGENT]")
	case "action_needed":
		return actionStyle.Render("[ACTION]")
	default:
		return fyiStyle.Render("[FYI]")
	}
}

func (m model) viewActionItems() string {
	var b strings.Builder

	// Header with counts
	selected, open, openFYI := 0, 0, 0
	for _, ai := range m.actionItems {
		if ai.handled() {
			continue
		}
		open++
		if ai.urgency == "fyi" {
			openFYI++
		}
		if ai.selected {
			selected++
		}
	}
	header := fmt.Sprintf("=== Action Items (%d selected / %d open / %d total) ===", selected, open, len(m.actionItems))
	if openFYI > 0 {
		header = fmt.Sprintf("=== Action Items (%d selected / %d open, %d of them on fyi emails / %d total) ===", selected, open, openFYI, len(m.actionItems))
	}
	b.WriteString(activeTab.Render(header))
	b.WriteString("\n\n")

	// List
	maxLines := m.height - 8
	lines := 0
	for i := m.actionOffset; i < len(m.actionItems); i++ {
		ai := m.actionItems[i]
		if lines+3 > maxLines {
			break
		}

		cursor := "  "
		if i == m.actionCursor {
			cursor = "> "
		}

		check := "[ ]"
		switch {
		case ai.status == pipeline.ActionUploaded:
			check = dimStyle.Render("[↑]")
		case ai.status == pipeline.ActionDone:
			check = dimStyle.Render("[✓]")
		case ai.status == pipeline.ActionDiscarded:
			check = dimStyle.Render("[–]")
		case ai.selected:
			check = activeTab.Render("[x]")
		}

		text := ai.text
		maxText := m.width - 10
		if maxText < 40 {
			maxText = 40
		}
		if len(text) > maxText {
			text = text[:maxText-3] + "..."
		}

		if ai.handled() {
			if i == m.actionCursor {
				cursor = activeTab.Render(cursor)
			}
			b.WriteString(fmt.Sprintf("%s%s %s\n", cursor, check, dimStyle.Render(text)))
		} else if i == m.actionCursor {
			b.WriteString(activeTab.Render(cursor) + fmt.Sprintf("%s %s\n", check, text))
		} else {
			b.WriteString(fmt.Sprintf("%s%s %s\n", cursor, check, text))
		}
		meta := fmt.Sprintf("      %s — %s", dimStyle.Render(ai.topic), fromStyle.Render(ai.from))
		if ai.urgency == "fyi" {
			meta = fmt.Sprintf("      %s %s — %s", fyiStyle.Render("[FYI]"), dimStyle.Render(ai.topic), fromStyle.Render(ai.from))
		}
		if ai.handled() {
			meta += dimStyle.Render(" — " + ai.status)
		}
		b.WriteString(meta + "\n")
		lines += 2
	}

	// Status / confirmation
	if m.statusMsg != "" {
		b.WriteString("\n")
		if m.confirming || m.quitConfirming {
			b.WriteString(actionStyle.Render("  "+m.statusMsg) + "\n")
		} else {
			b.WriteString(activeTab.Render("  "+m.statusMsg) + "\n")
		}
	}

	// Scroll indicator
	if len(m.actionItems) > 0 {
		b.WriteString(dimStyle.Render(fmt.Sprintf("\n  %d of %d", m.actionCursor+1, len(m.actionItems))))
	}

	b.WriteString("\n\n")
	b.WriteString(m.renderActionHelp())

	return b.String()
}

func (m model) renderHelp() string {
	parts := []string{
		"j/k navigate",
		"h/l account",
		"tab category",
		"g group/flat",
		"f toggle FYI",
		"t action items",
		"q quit",
	}
	return helpStyle.Render("  " + strings.Join(parts, "  |  "))
}

func (m model) renderActionHelp() string {
	parts := []string{
		"j/k navigate",
		"space select",
		"a select all",
		"u upload to Todoist",
		"d done",
		"x discard",
		"o reopen",
		"esc back",
	}
	return helpStyle.Render("  " + strings.Join(parts, "  |  "))
}
