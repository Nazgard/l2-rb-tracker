// Package httpapi — внешний слой: JSON API для трекера и страница для людей.
package httpapi

import (
	"context"
	"crypto/subtle"
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/doo9/l2-rb-tracker/server/internal/application"
	"github.com/doo9/l2-rb-tracker/server/internal/domain"
)

//go:embed web
var webFS embed.FS

const maxBody = 1 << 20 // 1 MiB

type Server struct {
	Ingest *application.IngestService
	Query  *application.QueryService
	Images *application.ImageService
	// Keys: токен -> имя клиента ("home-pc"). Имя клиента попадает в kills.client.
	Keys map[string]string
	Log  *slog.Logger
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/v1/ingest", s.auth(s.handleIngest))
	mux.HandleFunc("POST /api/v1/reconcile", s.auth(s.handleReconcile))
	mux.HandleFunc("POST /api/v1/boss-image", s.auth(s.handleSaveImage))
	mux.HandleFunc("GET /api/v1/bosses/{id}/image", s.handleImage)
	mux.HandleFunc("GET /api/v1/bosses", s.handleBosses)
	mux.HandleFunc("GET /api/v1/bosses/{id}/kills", s.handleKills)
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.Write([]byte("ok")) })
	web, _ := fs.Sub(webFS, "web")
	files := http.FileServerFS(web)
	mux.HandleFunc("GET /", func(w http.ResponseWriter, r *http.Request) {
		// embed не хранит время изменения, поэтому просим браузер всегда сверяться с сервером
		w.Header().Set("Cache-Control", "no-cache")
		files.ServeHTTP(w, r)
	})
	return s.logging(mux)
}

// ---- auth ----

type ctxKey struct{}

func (s *Server) auth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		tok, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		client, found := s.lookup(tok)
		if !ok || !found {
			w.Header().Set("WWW-Authenticate", `Bearer realm="rb-tracker"`)
			writeJSON(w, http.StatusUnauthorized, errBody("unauthorized"))
			return
		}
		next(w, r.WithContext(context.WithValue(r.Context(), ctxKey{}, client)))
	}
}

// lookup сравнивает токен за константное время по всем ключам.
func (s *Server) lookup(tok string) (string, bool) {
	var client string
	found := false
	for k, c := range s.Keys {
		if subtle.ConstantTimeCompare([]byte(k), []byte(tok)) == 1 {
			client, found = c, true
		}
	}
	return client, found
}

// ---- ingest ----

type ingestReq struct {
	Bosses []bossIn `json:"bosses"`
	Kills  []killIn `json:"kills"`
	// Deleted — external_id смертей, удалённых в трекере.
	Deleted []string `json:"deleted"`
}

type bossIn struct {
	Name            string   `json:"name"`
	Aliases         []string `json:"aliases"`
	RespawnMinHours *float64 `json:"respawn_min_hours"`
	RespawnMaxHours *float64 `json:"respawn_max_hours"`
	Active          *bool    `json:"is_active"`
	L2CID           *int64   `json:"l2c_id"`
	L2CGame         string   `json:"l2c_game"`
}

type killIn struct {
	Boss        string     `json:"boss"`
	KilledAt    time.Time  `json:"killed_at"`
	ExternalID  string     `json:"external_id"`
	WindowLabel string     `json:"window_label"`
	LastHPPct   *float64   `json:"last_hp_pct"`
	Source      string     `json:"source"`
	Note        string     `json:"note"`
	RespawnFrom *time.Time `json:"respawn_from"`
	RespawnTo   *time.Time `json:"respawn_to"`
}

func (s *Server) handleIngest(w http.ResponseWriter, r *http.Request) {
	var req ingestReq
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxBody))
	if err := dec.Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, errBody("bad json: "+err.Error()))
		return
	}
	cmd := application.IngestCommand{Client: r.Context().Value(ctxKey{}).(string), Deleted: req.Deleted}
	for _, b := range req.Bosses {
		active := b.Active == nil || *b.Active
		cmd.Bosses = append(cmd.Bosses, domain.Boss{
			Name: strings.TrimSpace(b.Name), Aliases: b.Aliases,
			RespawnMinHours: b.RespawnMinHours, RespawnMaxHours: b.RespawnMaxHours, Active: active, L2CID: b.L2CID, L2CGame: b.L2CGame,
		})
	}
	for _, k := range req.Kills {
		cmd.Kills = append(cmd.Kills, application.KillInput{
			BossName: k.Boss,
			Kill: domain.Kill{
				KilledAt: k.KilledAt, ExternalID: k.ExternalID, WindowLabel: k.WindowLabel,
				LastHPPct: k.LastHPPct, Source: k.Source, Note: k.Note,
				RespawnFrom: k.RespawnFrom, RespawnTo: k.RespawnTo,
			},
		})
	}
	res, err := s.Ingest.Ingest(r.Context(), cmd)
	if err != nil {
		s.fail(w, err)
		return
	}
	writeJSON(w, http.StatusOK, res)
}

// ---- reconcile ----

type reconcileReq struct {
	Kills  []string `json:"kills"`  // external_id всех смертей, которые есть в трекере
	Bosses []string `json:"bosses"` // имена всех боссов трекера
	// Images — имена боссов, у которых в трекере есть картинка. Не передан (null) — картинки не трогаем
	// (старые версии трекера); пустой список [] — удалить все.
	Images []string `json:"images"`
}

const maxReconcileBody = 16 << 20 // 16 MiB: списки ключей большие, но это разовая операция

func (s *Server) handleReconcile(w http.ResponseWriter, r *http.Request) {
	var req reconcileReq
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxReconcileBody)).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, errBody("bad json: "+err.Error()))
		return
	}
	client := r.Context().Value(ctxKey{}).(string)
	res, err := s.Ingest.Reconcile(r.Context(), client, req.Kills, req.Bosses)
	if err != nil {
		s.fail(w, err)
		return
	}
	if req.Images != nil {
		n, err := s.Images.Reconcile(r.Context(), req.Images)
		if err != nil {
			s.fail(w, err)
			return
		}
		res.ImagesDeleted = n
	}
	s.Log.Info("reconcile", "client", client, "kills_deleted", res.KillsDeleted, "bosses_deleted", res.BossesDeleted, "images_deleted", res.ImagesDeleted)
	writeJSON(w, http.StatusOK, res)
}

// ---- images ----

// handleSaveImage принимает портрет босса: тело — сами байты картинки, ?boss=Имя.
func (s *Server) handleSaveImage(w http.ResponseWriter, r *http.Request) {
	name := strings.TrimSpace(r.URL.Query().Get("boss"))
	if name == "" {
		writeJSON(w, http.StatusBadRequest, errBody("boss is required"))
		return
	}
	data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, domain.MaxImageBytes+1))
	if err != nil {
		writeJSON(w, http.StatusRequestEntityTooLarge, errBody("image is too large"))
		return
	}
	changed, err := s.Images.Save(r.Context(), name, data)
	if err != nil {
		s.fail(w, err)
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"changed": changed})
}

func (s *Server) handleImage(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, errBody("bad id"))
		return
	}
	img, err := s.Images.Get(r.Context(), id)
	if err != nil {
		s.fail(w, err)
		return
	}
	etag := `"` + img.Version + `"`
	w.Header().Set("ETag", etag)
	w.Header().Set("Cache-Control", "public, max-age=86400") // адрес содержит версию (?v=), поэтому кэшировать безопасно
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if r.Header.Get("If-None-Match") == etag {
		w.WriteHeader(http.StatusNotModified)
		return
	}
	w.Header().Set("Content-Type", img.ContentType)
	_, _ = w.Write(img.Data)
}

// ---- read ----

type killOut struct {
	ID          int64      `json:"id"`
	KilledAt    time.Time  `json:"killed_at"`
	Client      string     `json:"client"`
	WindowLabel string     `json:"window_label"`
	LastHPPct   *float64   `json:"last_hp_pct"`
	Source      string     `json:"source"`
	Note        string     `json:"note"`
	RespawnFrom *time.Time `json:"respawn_from,omitempty"`
	RespawnTo   *time.Time `json:"respawn_to,omitempty"`
}

func toKillOut(k domain.Kill) killOut {
	return killOut{k.ID, k.KilledAt, k.Client, k.WindowLabel, k.LastHPPct, k.Source, k.Note, k.RespawnFrom, k.RespawnTo}
}

type statusOut struct {
	ID          int64      `json:"id"`
	Name        string     `json:"name"`
	Image       string     `json:"image,omitempty"` // адрес портрета, если он есть
	L2CID       *int64     `json:"l2c_id"`
	L2CGame     string     `json:"l2c_game"`
	State       string     `json:"state"`
	LastKill    *killOut   `json:"last_kill"`
	RespawnFrom *time.Time `json:"respawn_from"`
	RespawnTo   *time.Time `json:"respawn_to"`
}

func (s *Server) handleBosses(w http.ResponseWriter, r *http.Request) {
	sts, err := s.Query.Statuses(r.Context())
	if err != nil {
		s.fail(w, err)
		return
	}
	out := make([]statusOut, 0, len(sts))
	for _, st := range sts {
		o := statusOut{ID: st.Boss.ID, Name: st.Boss.Name, L2CID: st.Boss.L2CID, L2CGame: st.Boss.L2CGame, State: string(st.State),
			RespawnFrom: st.RespawnFrom, RespawnTo: st.RespawnTo}
		if st.ImageVersion != "" {
			o.Image = fmt.Sprintf("/api/v1/bosses/%d/image?v=%s", st.Boss.ID, st.ImageVersion)
		}
		if st.LastKill != nil {
			k := toKillOut(*st.LastKill)
			o.LastKill = &k
		}
		out = append(out, o)
	}
	writeJSON(w, http.StatusOK, out)
}

func (s *Server) handleKills(w http.ResponseWriter, r *http.Request) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, errBody("bad id"))
		return
	}
	limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
	b, ks, err := s.Query.History(r.Context(), id, limit)
	if err != nil {
		s.fail(w, err)
		return
	}
	out := make([]killOut, 0, len(ks))
	for _, k := range ks {
		out = append(out, toKillOut(k))
	}
	writeJSON(w, http.StatusOK, map[string]any{"boss": b.Name, "kills": out})
}

// ---- plumbing ----

func (s *Server) fail(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, domain.ErrBossNotFound), errors.Is(err, domain.ErrImageNotFound):
		writeJSON(w, http.StatusNotFound, errBody("not found"))
	case errors.Is(err, domain.ErrInvalid):
		writeJSON(w, http.StatusBadRequest, errBody(err.Error()))
	default:
		s.Log.Error("request failed", "err", err)
		writeJSON(w, http.StatusInternalServerError, errBody("internal error"))
	}
}

func errBody(msg string) map[string]string { return map[string]string{"error": msg} }

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

type statusRecorder struct {
	http.ResponseWriter
	code int
}

func (r *statusRecorder) WriteHeader(c int) { r.code = c; r.ResponseWriter.WriteHeader(c) }

func (s *Server) logging(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		rec := &statusRecorder{ResponseWriter: w, code: 200}
		next.ServeHTTP(rec, r)
		if r.URL.Path != "/healthz" {
			s.Log.Info("http", "method", r.Method, "path", r.URL.Path, "status", rec.code, "dur", time.Since(start).Round(time.Millisecond))
		}
	})
}
