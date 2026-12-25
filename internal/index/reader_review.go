package index

import (
	"context"

	"github.com/fmind/brain-framework/v41/internal/model"
)

// LoadReviewGraph loads all records, aliases, links, and note tasks directly from SQLite v7.
func (r *Reader) LoadReviewGraph(ctx context.Context) (ReviewGraph, error) {
	if !r.Available() {
		return ReviewGraph{}, ErrStale
	}
	nodes, err := r.loadReviewNodes(ctx)
	if err != nil {
		return ReviewGraph{}, err
	}
	if err := r.loadReviewAliases(ctx, nodes); err != nil {
		return ReviewGraph{}, err
	}
	if err := r.loadReviewLinks(ctx, nodes); err != nil {
		return ReviewGraph{}, err
	}
	if err := r.loadReviewTasks(ctx, nodes); err != nil {
		return ReviewGraph{}, err
	}
	return ReviewGraph{Nodes: nodes}, nil
}

func (r *Reader) loadReviewNodes(ctx context.Context) (map[string]*ReviewNode, error) {
	nodes := map[string]*ReviewNode{}
	rows, err := r.db.QueryContext(ctx, "SELECT ref, source, kind, type, status, title, updated, eff_ts, sort_ts, ingested_at, stale_after, review_aliases FROM records")
	if err != nil {
		return nil, err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var n ReviewNode
		var rev int
		if err := rows.Scan(&n.Ref, &n.Source, &n.Kind, &n.Type, &n.Status, &n.Title, &n.Updated, &n.EffTS, &n.SortTS, &n.IngestedAt, &n.StaleAfter, &rev); err != nil {
			return nil, err
		}
		n.ReviewAliases = rev != 0
		nodes[n.Ref] = &n
	}
	return nodes, rows.Err()
}

func (r *Reader) loadReviewAliases(ctx context.Context, nodes map[string]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT ref, alias FROM aliases")
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var ref, alias string
		if err := rows.Scan(&ref, &alias); err != nil {
			return err
		}
		if n, ok := nodes[ref]; ok {
			n.Aliases = append(n.Aliases, alias)
		}
	}
	return rows.Err()
}

func (r *Reader) loadReviewLinks(ctx context.Context, nodes map[string]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT src_ref, to_ref, kind, anchor, section, rel FROM links")
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var src string
		var lk ReviewLink
		if err := rows.Scan(&src, &lk.To, &lk.Kind, &lk.Anchor, &lk.Section, &lk.Rel); err != nil {
			return err
		}
		if n, ok := nodes[src]; ok {
			n.Links = append(n.Links, lk)
		}
	}
	return rows.Err()
}

func (r *Reader) loadReviewTasks(ctx context.Context, nodes map[string]*ReviewNode) error {
	rows, err := r.db.QueryContext(ctx, "SELECT ref, section, text, done, due FROM note_tasks")
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()
	for rows.Next() {
		var ref, due string
		var tk model.Task
		var done int
		if err := rows.Scan(&ref, &tk.Section, &tk.Text, &done, &due); err != nil {
			return err
		}
		tk.Done = done != 0
		if due != "" {
			tk.Meta = map[string]string{"due": due}
		}
		if n, ok := nodes[ref]; ok {
			n.Tasks = append(n.Tasks, tk)
		}
	}
	return rows.Err()
}
