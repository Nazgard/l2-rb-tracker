// Package sqlite — адаптер портов application к SQLite (чистый Go, без cgo:
// собирается кросс-компиляцией под Linux-VDS прямо с Windows).
package sqlite

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	_ "modernc.org/sqlite"

	"github.com/doo9/l2-rb-tracker/server/internal/application"
	"github.com/doo9/l2-rb-tracker/server/internal/domain"
)

const schema = `
CREATE TABLE IF NOT EXISTS bosses (
    id                 INTEGER PRIMARY KEY,
    name               TEXT NOT NULL UNIQUE COLLATE NOCASE,
    aliases            TEXT NOT NULL DEFAULT '[]',
    respawn_min_hours  REAL,
    respawn_max_hours  REAL,
    is_active          INTEGER NOT NULL DEFAULT 1,
    l2c_id             INTEGER,                   -- id NPC на l2central.info
    l2c_game           TEXT NOT NULL DEFAULT 'main'
);
CREATE TABLE IF NOT EXISTS kills (
    id            INTEGER PRIMARY KEY,
    boss_id       INTEGER NOT NULL REFERENCES bosses(id) ON DELETE CASCADE,
    killed_at     INTEGER NOT NULL,           -- unix seconds, UTC
    client        TEXT    NOT NULL,
    external_id   TEXT    NOT NULL,
    window_label  TEXT    NOT NULL DEFAULT '',
    last_hp_pct   REAL,
    source        TEXT    NOT NULL DEFAULT '',
    note          TEXT    NOT NULL DEFAULT '',
    respawn_from  INTEGER,
    respawn_to    INTEGER,
    created_at    INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE (client, external_id)
);
CREATE INDEX IF NOT EXISTS idx_kills_boss_time ON kills(boss_id, killed_at DESC);
CREATE TABLE IF NOT EXISTS boss_images (
    boss_id      INTEGER PRIMARY KEY REFERENCES bosses(id) ON DELETE CASCADE,
    content_type TEXT NOT NULL,
    version      TEXT NOT NULL,
    data         BLOB NOT NULL
);
`

type Store struct{ db *sql.DB }

// Open открывает (и мигрирует) базу. path может быть ":memory:" для тестов.
func Open(path string) (*Store, error) {
	dsn := fmt.Sprintf("file:%s?_pragma=busy_timeout(5000)&_pragma=journal_mode(WAL)&_pragma=foreign_keys(1)", path)
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	// Один писатель — нет SQLITE_BUSY; к тому же :memory: живёт только в одном соединении.
	db.SetMaxOpenConns(1)
	if _, err := db.Exec(schema); err != nil {
		db.Close()
		return nil, fmt.Errorf("migrate: %w", err)
	}
	if err := migrate(db); err != nil {
		db.Close()
		return nil, fmt.Errorf("migrate: %w", err)
	}
	return &Store{db: db}, nil
}

// migrate добавляет колонки, появившиеся после первых версий схемы.
func migrate(db *sql.DB) error {
	rows, err := db.Query(`SELECT name FROM pragma_table_info('bosses')`)
	if err != nil {
		return err
	}
	have := map[string]bool{}
	for rows.Next() {
		var n string
		if err := rows.Scan(&n); err != nil {
			rows.Close()
			return err
		}
		have[n] = true
	}
	rows.Close()
	if !have["l2c_id"] {
		q := `ALTER TABLE bosses ADD COLUMN l2c_id INTEGER`
		if have["npc_id"] { // промежуточное имя колонки из ранней сборки
			q = `ALTER TABLE bosses RENAME COLUMN npc_id TO l2c_id`
		}
		if _, err := db.Exec(q); err != nil {
			return err
		}
	}
	if !have["l2c_game"] {
		if _, err := db.Exec(`ALTER TABLE bosses ADD COLUMN l2c_game TEXT NOT NULL DEFAULT 'main'`); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) Close() error { return s.db.Close() }

// ---- BossRepository ----

func (s *Store) UpsertByName(ctx context.Context, b domain.Boss) (domain.Boss, error) {
	aliases, _ := json.Marshal(nonNil(b.Aliases))
	err := s.db.QueryRowContext(ctx, `
		INSERT INTO bosses(name, aliases, respawn_min_hours, respawn_max_hours, is_active, l2c_id, l2c_game)
		VALUES(?,?,?,?,?,?,?)
		ON CONFLICT(name) DO UPDATE SET
			aliases=excluded.aliases,
			respawn_min_hours=excluded.respawn_min_hours,
			respawn_max_hours=excluded.respawn_max_hours,
			is_active=excluded.is_active,
			l2c_id=excluded.l2c_id,
			l2c_game=excluded.l2c_game
		RETURNING id`,
		b.Name, string(aliases), b.RespawnMinHours, b.RespawnMaxHours, b.Active, b.L2CID, gameOrMain(b.L2CGame)).Scan(&b.ID)
	return b, err
}

func (s *Store) List(ctx context.Context) ([]domain.Boss, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id,name,aliases,respawn_min_hours,respawn_max_hours,is_active,l2c_id,l2c_game
		FROM bosses ORDER BY name`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []domain.Boss
	for rows.Next() {
		b, err := scanBoss(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, b)
	}
	return out, rows.Err()
}

func (s *Store) Get(ctx context.Context, id int64) (domain.Boss, error) {
	row := s.db.QueryRowContext(ctx, `
		SELECT id,name,aliases,respawn_min_hours,respawn_max_hours,is_active,l2c_id,l2c_game
		FROM bosses WHERE id=?`, id)
	b, err := scanBoss(row)
	if errors.Is(err, sql.ErrNoRows) {
		return domain.Boss{}, domain.ErrBossNotFound
	}
	return b, err
}

type scanner interface{ Scan(dest ...any) error }

func scanBoss(r scanner) (domain.Boss, error) {
	var b domain.Boss
	var aliases string
	var lo, hi sql.NullFloat64
	var l2c sql.NullInt64
	if err := r.Scan(&b.ID, &b.Name, &aliases, &lo, &hi, &b.Active, &l2c, &b.L2CGame); err != nil {
		return b, err
	}
	if l2c.Valid {
		b.L2CID = &l2c.Int64
	}
	_ = json.Unmarshal([]byte(aliases), &b.Aliases)
	b.RespawnMinHours, b.RespawnMaxHours = nullFloat(lo), nullFloat(hi)
	return b, nil
}

// ---- KillRepository ----

func (s *Store) Upsert(ctx context.Context, k domain.Kill, dedupe time.Duration) (application.UpsertOutcome, error) {
	// Соединение одно (SetMaxOpenConns(1)), транзакция исключает гонку «проверил — вставил».
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return "", err
	}
	defer tx.Rollback()

	t := k.KilledAt.Unix()
	var id int64
	err = tx.QueryRowContext(ctx, `SELECT id FROM kills WHERE client=? AND external_id=?`,
		k.Client, k.ExternalID).Scan(&id)
	switch {
	case err == nil:
		// Известный ключ — это правка. Окно дедупликации не применяем: явная правка важнее.
		// WHERE ... IS NOT: если данные те же, строка не меняется и это Duplicate (идемпотентный повтор).
		res, err := tx.ExecContext(ctx, `
			UPDATE kills SET boss_id=?, killed_at=?, window_label=?, last_hp_pct=?, source=?, note=?,
			                 respawn_from=?, respawn_to=?
			WHERE id=? AND (boss_id IS NOT ? OR killed_at IS NOT ? OR window_label IS NOT ? OR last_hp_pct IS NOT ?
			             OR source IS NOT ? OR note IS NOT ? OR respawn_from IS NOT ? OR respawn_to IS NOT ?)`,
			k.BossID, t, k.WindowLabel, k.LastHPPct, k.Source, k.Note, unixPtr(k.RespawnFrom), unixPtr(k.RespawnTo),
			id,
			k.BossID, t, k.WindowLabel, k.LastHPPct, k.Source, k.Note, unixPtr(k.RespawnFrom), unixPtr(k.RespawnTo))
		if err != nil {
			return "", err
		}
		n, _ := res.RowsAffected()
		if err := tx.Commit(); err != nil {
			return "", err
		}
		if n > 0 {
			return application.OutcomeUpdated, nil
		}
		return application.OutcomeDuplicate, nil
	case !errors.Is(err, sql.ErrNoRows):
		return "", err
	}

	w := int64(dedupe / time.Second)
	res, err := tx.ExecContext(ctx, `
		INSERT INTO kills(boss_id,killed_at,client,external_id,window_label,last_hp_pct,source,note,respawn_from,respawn_to)
		SELECT ?,?,?,?,?,?,?,?,?,?
		WHERE NOT EXISTS (SELECT 1 FROM kills WHERE boss_id=? AND killed_at BETWEEN ? AND ?)`,
		k.BossID, t, k.Client, k.ExternalID, k.WindowLabel, k.LastHPPct, k.Source, k.Note,
		unixPtr(k.RespawnFrom), unixPtr(k.RespawnTo),
		k.BossID, t-w, t+w)
	if err != nil {
		return "", err
	}
	n, _ := res.RowsAffected()
	if err := tx.Commit(); err != nil {
		return "", err
	}
	if n > 0 {
		return application.OutcomeAdded, nil
	}
	return application.OutcomeDuplicate, nil
}

func (s *Store) DeleteByExternalIDs(ctx context.Context, client string, ids []string) (int, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()
	total := 0
	for _, id := range ids {
		res, err := tx.ExecContext(ctx, `DELETE FROM kills WHERE client=? AND external_id=?`, client, id)
		if err != nil {
			return 0, err
		}
		n, _ := res.RowsAffected()
		total += int(n)
	}
	return total, tx.Commit()
}

const killCols = `id,boss_id,killed_at,client,external_id,window_label,last_hp_pct,source,note,respawn_from,respawn_to`

func (s *Store) LastPerBoss(ctx context.Context) (map[int64]domain.Kill, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT `+killCols+` FROM kills k
		WHERE id = (SELECT id FROM kills WHERE boss_id=k.boss_id ORDER BY killed_at DESC, id DESC LIMIT 1)`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[int64]domain.Kill{}
	for rows.Next() {
		k, err := scanKill(rows)
		if err != nil {
			return nil, err
		}
		out[k.BossID] = k
	}
	return out, rows.Err()
}

func (s *Store) ListByBoss(ctx context.Context, bossID int64, limit int) ([]domain.Kill, error) {
	rows, err := s.db.QueryContext(ctx,
		`SELECT `+killCols+` FROM kills WHERE boss_id=? ORDER BY killed_at DESC, id DESC LIMIT ?`, bossID, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []domain.Kill
	for rows.Next() {
		k, err := scanKill(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, k)
	}
	return out, rows.Err()
}

func scanKill(r scanner) (domain.Kill, error) {
	var k domain.Kill
	var at int64
	var hp sql.NullFloat64
	var rf, rt sql.NullInt64
	if err := r.Scan(&k.ID, &k.BossID, &at, &k.Client, &k.ExternalID, &k.WindowLabel, &hp,
		&k.Source, &k.Note, &rf, &rt); err != nil {
		return k, err
	}
	k.KilledAt = time.Unix(at, 0).UTC()
	k.LastHPPct = nullFloat(hp)
	k.RespawnFrom, k.RespawnTo = nullTime(rf), nullTime(rt)
	return k, nil
}

// ---- helpers ----

func gameOrMain(g string) string {
	if g == "" {
		return "main"
	}
	return g
}

func nonNil(s []string) []string {
	if s == nil {
		return []string{}
	}
	return s
}

func nullFloat(n sql.NullFloat64) *float64 {
	if !n.Valid {
		return nil
	}
	return &n.Float64
}

func nullTime(n sql.NullInt64) *time.Time {
	if !n.Valid {
		return nil
	}
	t := time.Unix(n.Int64, 0).UTC()
	return &t
}

func unixPtr(t *time.Time) any {
	if t == nil {
		return nil
	}
	return t.Unix()
}

// ---- зеркалирование (трекер — главная система) ----

// DeleteClientKillsExcept удаляет смерти клиента, которых нет в keep.
func (s *Store) DeleteClientKillsExcept(ctx context.Context, client string, keep []string) (int, error) {
	keepSet := make(map[string]struct{}, len(keep))
	for _, k := range keep {
		keepSet[k] = struct{}{}
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()
	rows, err := tx.QueryContext(ctx, `SELECT id, external_id FROM kills WHERE client=?`, client)
	if err != nil {
		return 0, err
	}
	var drop []int64
	for rows.Next() {
		var id int64
		var ext string
		if err := rows.Scan(&id, &ext); err != nil {
			rows.Close()
			return 0, err
		}
		if _, ok := keepSet[ext]; !ok {
			drop = append(drop, id)
		}
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return 0, err
	}
	rows.Close()
	for _, id := range drop {
		if _, err := tx.ExecContext(ctx, `DELETE FROM kills WHERE id=?`, id); err != nil {
			return 0, err
		}
	}
	return len(drop), tx.Commit()
}

// DeleteBossesExcept удаляет боссов, которых нет в keepNames (имена без учёта регистра)
// и у которых не осталось ни одной смерти — чужие смерти не теряем.
func (s *Store) DeleteBossesExcept(ctx context.Context, keepNames []string) (int, error) {
	keepSet := make(map[string]struct{}, len(keepNames))
	for _, n := range keepNames {
		keepSet[strings.ToLower(strings.TrimSpace(n))] = struct{}{}
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()
	rows, err := tx.QueryContext(ctx, `
		SELECT b.id, b.name FROM bosses b WHERE NOT EXISTS (SELECT 1 FROM kills k WHERE k.boss_id=b.id)`)
	if err != nil {
		return 0, err
	}
	var drop []int64
	for rows.Next() {
		var id int64
		var name string
		if err := rows.Scan(&id, &name); err != nil {
			rows.Close()
			return 0, err
		}
		if _, ok := keepSet[strings.ToLower(name)]; !ok {
			drop = append(drop, id)
		}
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return 0, err
	}
	rows.Close()
	for _, id := range drop {
		if _, err := tx.ExecContext(ctx, `DELETE FROM bosses WHERE id=?`, id); err != nil {
			return 0, err
		}
	}
	return len(drop), tx.Commit()
}

// ---- ImageRepository ----

func (s *Store) SaveBossImage(ctx context.Context, bossID int64, img domain.BossImage) (bool, error) {
	res, err := s.db.ExecContext(ctx, `
		INSERT INTO boss_images(boss_id, content_type, version, data) VALUES(?,?,?,?)
		ON CONFLICT(boss_id) DO UPDATE SET content_type=excluded.content_type, version=excluded.version, data=excluded.data
		WHERE boss_images.version IS NOT excluded.version`,
		bossID, img.ContentType, img.Version, img.Data)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

func (s *Store) GetBossImage(ctx context.Context, bossID int64) (domain.BossImage, error) {
	var img domain.BossImage
	err := s.db.QueryRowContext(ctx, `SELECT content_type, version, data FROM boss_images WHERE boss_id=?`, bossID).
		Scan(&img.ContentType, &img.Version, &img.Data)
	if errors.Is(err, sql.ErrNoRows) {
		return domain.BossImage{}, domain.ErrImageNotFound
	}
	return img, err
}

func (s *Store) DeleteImagesExcept(ctx context.Context, keep []int64) (int, error) {
	keepSet := make(map[int64]struct{}, len(keep))
	for _, id := range keep {
		keepSet[id] = struct{}{}
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()
	rows, err := tx.QueryContext(ctx, `SELECT boss_id FROM boss_images`)
	if err != nil {
		return 0, err
	}
	var drop []int64
	for rows.Next() {
		var id int64
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return 0, err
		}
		if _, ok := keepSet[id]; !ok {
			drop = append(drop, id)
		}
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return 0, err
	}
	rows.Close()
	for _, id := range drop {
		if _, err := tx.ExecContext(ctx, `DELETE FROM boss_images WHERE boss_id=?`, id); err != nil {
			return 0, err
		}
	}
	return len(drop), tx.Commit()
}

func (s *Store) ImageVersions(ctx context.Context) (map[int64]string, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT boss_id, version FROM boss_images`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[int64]string{}
	for rows.Next() {
		var id int64
		var v string
		if err := rows.Scan(&id, &v); err != nil {
			return nil, err
		}
		out[id] = v
	}
	return out, rows.Err()
}
