// Package application — сценарии использования. Зависит только от domain;
// всё внешнее (БД, время) описано портами ниже и реализуется снаружи.
package application

import (
	"context"
	"time"

	"github.com/doo9/l2-rb-tracker/server/internal/domain"
)

type BossRepository interface {
	// UpsertByName создаёт босса или обновляет существующего (имя без учёта регистра).
	UpsertByName(ctx context.Context, b domain.Boss) (domain.Boss, error)
	List(ctx context.Context) ([]domain.Boss, error)
	Get(ctx context.Context, id int64) (domain.Boss, error)
	// DeleteBossesExcept удаляет боссов, которых нет в keepNames и у которых не осталось смертей.
	DeleteBossesExcept(ctx context.Context, keepNames []string) (int, error)
}

type KillRepository interface {
	// Upsert сохраняет смерть по ключу (client, external_id):
	//   - ключ известен: запись обновляется (правка в трекере), если данные изменились, иначе Duplicate;
	//   - ключ новый: вставка, но если у босса уже есть смерть ближе чем dedupeWindow
	//     (второй ПК увидел ту же смерть) — Duplicate.
	Upsert(ctx context.Context, k domain.Kill, dedupeWindow time.Duration) (UpsertOutcome, error)
	// DeleteByExternalIDs удаляет смерти клиента с указанными ключами (чужие записи не трогает).
	// Возвращает, сколько реально удалено; неизвестные ключи игнорируются.
	DeleteByExternalIDs(ctx context.Context, client string, ids []string) (int, error)
	// DeleteClientKillsExcept удаляет смерти клиента, которых нет в keep.
	DeleteClientKillsExcept(ctx context.Context, client string, keep []string) (int, error)
	LastPerBoss(ctx context.Context) (map[int64]domain.Kill, error)
	ListByBoss(ctx context.Context, bossID int64, limit int) ([]domain.Kill, error)
}

// ImageRepository хранит портреты боссов.
type ImageRepository interface {
	// SaveBossImage сохраняет портрет; changed=false, если точно такой же уже сохранён.
	SaveBossImage(ctx context.Context, bossID int64, img domain.BossImage) (changed bool, err error)
	// GetBossImage возвращает портрет или domain.ErrImageNotFound.
	GetBossImage(ctx context.Context, bossID int64) (domain.BossImage, error)
	// ImageVersions — версии портретов по id боссов.
	ImageVersions(ctx context.Context) (map[int64]string, error)
	// DeleteImagesExcept удаляет портреты всех боссов, чьих id нет в keep. Возвращает, сколько удалено.
	DeleteImagesExcept(ctx context.Context, keep []int64) (int, error)
}

type UpsertOutcome string

const (
	OutcomeAdded     UpsertOutcome = "added"
	OutcomeUpdated   UpsertOutcome = "updated"
	OutcomeDuplicate UpsertOutcome = "duplicate"
)

type Clock interface{ Now() time.Time }

type ClockFunc func() time.Time

func (f ClockFunc) Now() time.Time { return f() }
