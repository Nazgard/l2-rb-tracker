package application

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/doo9/l2-rb-tracker/server/internal/domain"
)

// DefaultDedupeWindow — как «кулдаун» в самом трекере.
const DefaultDedupeWindow = 10 * time.Minute

// MaxBatch — защита от гигантских запросов.
const MaxBatch = 1000

// IngestCommand — пачка данных от одного клиента (трекера).
type IngestCommand struct {
	Client string // имя клиента берётся из его ключа, а не из тела запроса
	Bosses []domain.Boss
	Kills  []KillInput
	// Deleted — external_id смертей, удалённых в трекере.
	Deleted []string
}

type KillInput struct {
	BossName string
	domain.Kill
}

type Rejection struct {
	Index  int    `json:"index"`
	Kind   string `json:"kind"` // "boss" | "kill"
	Reason string `json:"reason"`
}

type IngestResult struct {
	BossesUpserted int         `json:"bosses_upserted"`
	KillsAdded     int         `json:"kills_added"`
	KillsUpdated   int         `json:"kills_updated"`
	KillsDeleted   int         `json:"kills_deleted"`
	KillsDuplicate int         `json:"kills_duplicate"`
	Rejected       []Rejection `json:"rejected"`
}

type IngestService struct {
	Bosses BossRepository
	Kills  KillRepository
	Clock  Clock
	Dedupe time.Duration
}

func NewIngestService(b BossRepository, k KillRepository, c Clock) *IngestService {
	return &IngestService{Bosses: b, Kills: k, Clock: c, Dedupe: DefaultDedupeWindow}
}

// Ingest идемпотентен: повторная отправка той же пачки ничего не меняет,
// поэтому клиент может смело ретраить при обрыве связи.
func (s *IngestService) Ingest(ctx context.Context, cmd IngestCommand) (IngestResult, error) {
	res := IngestResult{Rejected: []Rejection{}}
	if len(cmd.Bosses) > MaxBatch || len(cmd.Kills) > MaxBatch || len(cmd.Deleted) > MaxBatch {
		return res, errors.Join(domain.ErrInvalid, fmt.Errorf("batch is larger than %d", MaxBatch))
	}
	now := s.Clock.Now()

	for i, b := range cmd.Bosses {
		if err := b.Validate(); err != nil {
			res.Rejected = append(res.Rejected, Rejection{i, "boss", err.Error()})
			continue
		}
		if _, err := s.Bosses.UpsertByName(ctx, b); err != nil {
			return res, fmt.Errorf("upsert boss %q: %w", b.Name, err)
		}
		res.BossesUpserted++
	}

	if len(cmd.Deleted) > 0 {
		n, err := s.Kills.DeleteByExternalIDs(ctx, cmd.Client, cmd.Deleted)
		if err != nil {
			return res, fmt.Errorf("delete kills: %w", err)
		}
		res.KillsDeleted = n
	}

	if len(cmd.Kills) == 0 {
		return res, nil
	}
	known, err := s.Bosses.List(ctx)
	if err != nil {
		return res, err
	}
	for i, in := range cmd.Kills {
		boss, ok := findBoss(known, in.BossName)
		if !ok {
			res.Rejected = append(res.Rejected, Rejection{i, "kill", "unknown boss: " + in.BossName})
			continue
		}
		k := in.Kill
		k.BossID = boss.ID
		k.Client = cmd.Client
		k.KilledAt = k.KilledAt.UTC()
		if err := k.Validate(now); err != nil {
			res.Rejected = append(res.Rejected, Rejection{i, "kill", err.Error()})
			continue
		}
		out, err := s.Kills.Upsert(ctx, k, s.Dedupe)
		if err != nil {
			return res, fmt.Errorf("upsert kill: %w", err)
		}
		switch out {
		case OutcomeAdded:
			res.KillsAdded++
		case OutcomeUpdated:
			res.KillsUpdated++
		default:
			res.KillsDuplicate++
		}
	}
	return res, nil
}

func findBoss(bosses []domain.Boss, name string) (domain.Boss, bool) {
	for _, b := range bosses {
		if b.Matches(name) {
			return b, true
		}
	}
	return domain.Boss{}, false
}

// MaxReconcile — сколько ключей может прийти в одном запросе зеркалирования.
const MaxReconcile = 200000

type ReconcileResult struct {
	KillsDeleted  int `json:"kills_deleted"`
	BossesDeleted int `json:"bosses_deleted"`
	ImagesDeleted int `json:"images_deleted"`
}

// Reconcile делает серверные данные клиента точной копией его базы («трекер — главная система»):
// удаляет смерти клиента, которых нет в keepKills, и боссов, которых нет в keepBosses
// (боссов с чужими смертями не трогает). Вызывается после полной выгрузки.
func (s *IngestService) Reconcile(ctx context.Context, client string, keepKills, keepBosses []string) (ReconcileResult, error) {
	var res ReconcileResult
	if len(keepKills) > MaxReconcile || len(keepBosses) > MaxReconcile {
		return res, errors.Join(domain.ErrInvalid, fmt.Errorf("list is larger than %d", MaxReconcile))
	}
	n, err := s.Kills.DeleteClientKillsExcept(ctx, client, keepKills)
	if err != nil {
		return res, fmt.Errorf("reconcile kills: %w", err)
	}
	res.KillsDeleted = n
	n, err = s.Bosses.DeleteBossesExcept(ctx, keepBosses)
	if err != nil {
		return res, fmt.Errorf("reconcile bosses: %w", err)
	}
	res.BossesDeleted = n
	return res, nil
}
