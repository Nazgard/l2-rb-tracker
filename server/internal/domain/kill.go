package domain

import (
	"errors"
	"strings"
	"time"
)

// Kill — зафиксированная смерть босса.
type Kill struct {
	ID          int64
	BossID      int64
	KilledAt    time.Time // всегда UTC
	Client      string    // чьим ключом пришло (например "home-pc")
	ExternalID  string    // идемпотентный ключ от клиента
	WindowLabel string
	LastHPPct   *float64
	Source      string
	Note        string
	RespawnFrom *time.Time // заданное клиентом окно (если у босса нет своего)
	RespawnTo   *time.Time
}

// MaxFutureSkew — насколько смерть может «опережать» часы сервера (рассинхрон часов ПК).
const MaxFutureSkew = 5 * time.Minute

func (k Kill) Validate(now time.Time) error {
	if strings.TrimSpace(k.ExternalID) == "" {
		return errors.Join(ErrInvalid, errors.New("external_id is empty"))
	}
	if k.KilledAt.IsZero() {
		return errors.Join(ErrInvalid, errors.New("killed_at is empty"))
	}
	if k.KilledAt.After(now.Add(MaxFutureSkew)) {
		return errors.Join(ErrInvalid, errors.New("killed_at is in the future"))
	}
	if k.LastHPPct != nil && (*k.LastHPPct < 0 || *k.LastHPPct > 100) {
		return errors.Join(ErrInvalid, errors.New("last_hp_pct out of range"))
	}
	return nil
}

// SpawnState — где босс относительно окна респауна.
type SpawnState string

const (
	StateUnknown SpawnState = "unknown" // смертей нет или окно неизвестно
	StateWaiting SpawnState = "waiting" // окно ещё не началось
	StateWindow  SpawnState = "window"  // идёт окно респауна, может появиться
	StateSpawned SpawnState = "spawned" // окно закончилось, босс должен стоять
)

// BossStatus — босс + последняя смерть + вычисленное окно респауна.
type BossStatus struct {
	Boss        Boss
	LastKill    *Kill
	RespawnFrom *time.Time
	RespawnTo   *time.Time
	State       SpawnState
	// ImageVersion — версия портрета босса; пусто, если картинки нет.
	ImageVersion string
}

// NewBossStatus считает окно респауна и состояние на момент now.
// Окно босса главнее сохранённого в смерти (как и в самом трекере).
func NewBossStatus(b Boss, last *Kill, now time.Time) BossStatus {
	st := BossStatus{Boss: b, LastKill: last, State: StateUnknown}
	if last == nil {
		return st
	}
	if from, to, ok := b.RespawnWindow(last.KilledAt); ok {
		st.RespawnFrom, st.RespawnTo = &from, &to
	} else if last.RespawnFrom != nil {
		to := last.RespawnFrom
		if last.RespawnTo != nil {
			to = last.RespawnTo
		}
		st.RespawnFrom, st.RespawnTo = last.RespawnFrom, to
	}
	switch {
	case st.RespawnFrom == nil:
	case now.Before(*st.RespawnFrom):
		st.State = StateWaiting
	case !now.After(*st.RespawnTo):
		st.State = StateWindow
	default:
		st.State = StateSpawned
	}
	return st
}
