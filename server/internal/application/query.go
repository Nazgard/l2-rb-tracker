package application

import (
	"context"

	"github.com/doo9/l2-rb-tracker/server/internal/domain"
)

type QueryService struct {
	Bosses BossRepository
	Kills  KillRepository
	Clock  Clock
	// Images необязателен: без него портретов в статусах нет.
	Images ImageRepository
}

func NewQueryService(b BossRepository, k KillRepository, c Clock) *QueryService {
	return &QueryService{Bosses: b, Kills: k, Clock: c}
}

// Statuses — все активные боссы с последней смертью и окном респауна.
func (s *QueryService) Statuses(ctx context.Context) ([]domain.BossStatus, error) {
	bosses, err := s.Bosses.List(ctx)
	if err != nil {
		return nil, err
	}
	last, err := s.Kills.LastPerBoss(ctx)
	if err != nil {
		return nil, err
	}
	var versions map[int64]string
	if s.Images != nil {
		if versions, err = s.Images.ImageVersions(ctx); err != nil {
			return nil, err
		}
	}
	now := s.Clock.Now()
	out := make([]domain.BossStatus, 0, len(bosses))
	for _, b := range bosses {
		if !b.Active {
			continue
		}
		var lk *domain.Kill
		if k, ok := last[b.ID]; ok {
			lk = &k
		}
		st := domain.NewBossStatus(b, lk, now)
		st.ImageVersion = versions[b.ID]
		out = append(out, st)
	}
	return out, nil
}

const maxHistory = 500

// History — последние смерти босса (новые первыми).
func (s *QueryService) History(ctx context.Context, bossID int64, limit int) (domain.Boss, []domain.Kill, error) {
	if limit <= 0 || limit > maxHistory {
		limit = 50
	}
	b, err := s.Bosses.Get(ctx, bossID)
	if err != nil {
		return domain.Boss{}, nil, err
	}
	ks, err := s.Kills.ListByBoss(ctx, bossID, limit)
	return b, ks, err
}
