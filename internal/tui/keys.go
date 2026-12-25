package tui

import "charm.land/bubbles/v2/key"

type keyMap struct {
	Tab1    key.Binding
	Tab2    key.Binding
	Tab3    key.Binding
	Tab4    key.Binding
	NextTab key.Binding
	PrevTab key.Binding

	Up   key.Binding
	Down key.Binding
	Home key.Binding
	End  key.Binding

	Search key.Binding
	Escape key.Binding
	Zoom   key.Binding
	Detail key.Binding
	DetUp  key.Binding
	DetDn  key.Binding

	Filter     key.Binding
	Attn       key.Binding
	Group      key.Binding
	Mode       key.Binding
	Sort       key.Binding
	Order      key.Binding
	JumpLogs   key.Binding
	JumpEvents key.Binding
	Refresh    key.Binding
	Pause      key.Binding
	Theme      key.Binding
	Help       key.Binding
	Quit       key.Binding
	ForceQ     key.Binding
}

func defaultKeyMap() keyMap {
	return keyMap{
		Tab1:    key.NewBinding(key.WithKeys("1"), key.WithHelp("1-4", "tabs")),
		Tab2:    key.NewBinding(key.WithKeys("2")),
		Tab3:    key.NewBinding(key.WithKeys("3")),
		Tab4:    key.NewBinding(key.WithKeys("4")),
		NextTab: key.NewBinding(key.WithKeys("tab"), key.WithHelp("tab", "next tab")),
		PrevTab: key.NewBinding(key.WithKeys("shift+tab"), key.WithHelp("shift+tab", "prev tab")),

		Up:   key.NewBinding(key.WithKeys("up", "k"), key.WithHelp("↑/k", "up")),
		Down: key.NewBinding(key.WithKeys("down", "j"), key.WithHelp("↓/j", "down")),
		Home: key.NewBinding(key.WithKeys("home"), key.WithHelp("home", "first")),
		End:  key.NewBinding(key.WithKeys("end"), key.WithHelp("end", "last")),

		Search: key.NewBinding(key.WithKeys("/"), key.WithHelp("/", "search")),
		Escape: key.NewBinding(key.WithKeys("esc"), key.WithHelp("esc", "back/clear")),
		Zoom:   key.NewBinding(key.WithKeys("enter"), key.WithHelp("enter", "zoom")),
		Detail: key.NewBinding(key.WithKeys("d"), key.WithHelp("d", "detail")),
		DetUp:  key.NewBinding(key.WithKeys("[", "pgup"), key.WithHelp("[/]", "scroll detail")),
		DetDn:  key.NewBinding(key.WithKeys("]", "pgdown")),

		Filter:     key.NewBinding(key.WithKeys("f"), key.WithHelp("f", "filter")),
		Attn:       key.NewBinding(key.WithKeys("a"), key.WithHelp("a", "attention")),
		Group:      key.NewBinding(key.WithKeys("g"), key.WithHelp("g", "group/src/loop")),
		Mode:       key.NewBinding(key.WithKeys("m"), key.WithHelp("m", "mode")),
		Sort:       key.NewBinding(key.WithKeys("s"), key.WithHelp("s", "sort")),
		Order:      key.NewBinding(key.WithKeys("o"), key.WithHelp("o", "order")),
		JumpLogs:   key.NewBinding(key.WithKeys("L"), key.WithHelp("L", "loop logs")),
		JumpEvents: key.NewBinding(key.WithKeys("E"), key.WithHelp("E", "loop events")),
		Refresh:    key.NewBinding(key.WithKeys("r"), key.WithHelp("r", "refresh")),
		Pause:      key.NewBinding(key.WithKeys("p"), key.WithHelp("p", "pause")),
		Theme:      key.NewBinding(key.WithKeys("t"), key.WithHelp("t", "theme")),
		Help:       key.NewBinding(key.WithKeys("?"), key.WithHelp("?", "help")),
		Quit:       key.NewBinding(key.WithKeys("q"), key.WithHelp("q", "quit")),
		ForceQ:     key.NewBinding(key.WithKeys("ctrl+c")),
	}
}

// ShortHelp returns compact footer bindings.
func (k keyMap) ShortHelp() []key.Binding {
	return []key.Binding{k.Tab1, k.Search, k.Attn, k.Filter, k.Sort, k.Zoom, k.Detail, k.Pause, k.Theme, k.Help, k.Quit}
}

// FullHelp returns grouped bindings when expanded help is toggled.
func (k keyMap) FullHelp() [][]key.Binding {
	return [][]key.Binding{
		{k.Tab1, k.NextTab, k.PrevTab, k.Up, k.Down},
		{k.Search, k.Escape, k.Zoom, k.Detail, k.DetUp},
		{k.Attn, k.Filter, k.Group, k.Mode, k.Sort},
		{k.Order, k.JumpLogs, k.JumpEvents, k.Refresh, k.Pause},
		{k.Theme, k.Home, k.End, k.Help, k.Quit},
	}
}
