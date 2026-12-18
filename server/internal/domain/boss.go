// Package domain — ядро: сущности и правила, не зависящие ни от БД, ни от HTTP.
package domain

import (
	"errors"
	"strings"
	"time"
)

var (
	ErrBossNotFound = errors.New("boss not found")
	ErrInvalid      = errors.New("invalid input")
)

// Boss — рейд-босс. RespawnMin/MaxHours == nil означает «окно респауна неизвестно».
type Boss struct {
	ID              int64
	Name            string
	Aliases         []string
	RespawnMinHours *float64
	RespawnMaxHours *float64
	Active          bool
	// L2CID — id босса (NPC) на l2central.info; по нему строится ссылка на странице. nil — ссылки нет.
	L2CID *int64
	// L2CGame — раздел сайта: main | essence | classic (пусто = main).
	L2CGame string
}

// L2CGames — допустимые разделы l2central.info.
var L2CGames = map[string]bool{"main": true, "essence": true, "classic": true}

func (b Boss) Validate() error {
	if strings.TrimSpace(b.Name) == "" {
		return errors.Join(ErrInvalid, errors.New("boss name is empty"))
	}
	for _, h := range []*float64{b.RespawnMinHours, b.RespawnMaxHours} {
		if h != nil && *h < 0 {
			return errors.Join(ErrInvalid, errors.New("respawn hours must be >= 0"))
		}
	}
	if b.L2CID != nil && *b.L2CID <= 0 {
		return errors.Join(ErrInvalid, errors.New("l2c_id must be > 0"))
	}
	if b.L2CGame != "" && !L2CGames[b.L2CGame] {
		return errors.Join(ErrInvalid, errors.New("l2c_game must be main, essence or classic"))
	}
	if b.RespawnMinHours != nil && b.RespawnMaxHours != nil && *b.RespawnMinHours > *b.RespawnMaxHours {
		return errors.Join(ErrInvalid, errors.New("respawn min > max"))
	}
	return nil
}

// Matches сравнивает имя с названием и вариантами написания без учёта регистра.
func (b Boss) Matches(name string) bool {
	name = strings.TrimSpace(name)
	if strings.EqualFold(b.Name, name) {
		return true
	}
	for _, a := range b.Aliases {
		if strings.EqualFold(strings.TrimSpace(a), name) {
			return true
		}
	}
	return false
}

// RespawnWindow — окно респауна после смерти в момент killedAt.
func (b Boss) RespawnWindow(killedAt time.Time) (from, to time.Time, ok bool) {
	lo, hi := b.RespawnMinHours, b.RespawnMaxHours
	switch {
	case lo == nil && hi == nil:
		return time.Time{}, time.Time{}, false
	case lo == nil:
		lo = hi
	case hi == nil:
		hi = lo
	}
	return killedAt.Add(hoursToDuration(*lo)), killedAt.Add(hoursToDuration(*hi)), true
}

func hoursToDuration(h float64) time.Duration {
	return time.Duration(h * float64(time.Hour))
}
