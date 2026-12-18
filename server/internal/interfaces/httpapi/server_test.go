package httpapi_test

import (
	"bytes"
	"encoding/json"
	"github.com/doo9/l2-rb-tracker/server/internal/domain"
	"image"
	"image/png"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/doo9/l2-rb-tracker/server/internal/application"
	"github.com/doo9/l2-rb-tracker/server/internal/infrastructure/sqlite"
	"github.com/doo9/l2-rb-tracker/server/internal/interfaces/httpapi"
)

const token = "0123456789abcdef-test"

func newServer(t *testing.T, now time.Time) *httptest.Server {
	t.Helper()
	store, err := sqlite.Open(":memory:")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	clock := application.ClockFunc(func() time.Time { return now })
	query := application.NewQueryService(store, store, clock)
	query.Images = store
	api := &httpapi.Server{
		Ingest: application.NewIngestService(store, store, clock),
		Query:  query,
		Images: application.NewImageService(store, store),
		Keys:   map[string]string{token: "home-pc"},
		Log:    slog.New(slog.NewTextHandler(io.Discard, nil)),
	}
	ts := httptest.NewServer(api.Handler())
	t.Cleanup(ts.Close)
	return ts
}

func post(t *testing.T, ts *httptest.Server, auth, body string) (int, map[string]any) {
	t.Helper()
	req, _ := http.NewRequest("POST", ts.URL+"/api/v1/ingest", strings.NewReader(body))
	if auth != "" {
		req.Header.Set("Authorization", "Bearer "+auth)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

func TestEditKillByExternalID(t *testing.T) {
	now := time.Date(2026, 12, 18, 12, 0, 0, 0, time.UTC)
	ts := newServer(t, now)
	boss := `"bosses":[{"name":"Баюм","respawn_min_hours":6,"respawn_max_hours":8}]`
	kill := func(at string) string {
		return `{` + boss + `,"kills":[{"boss":"Баюм","killed_at":"` + at + `","external_id":"uid-1","note":"n"}]}`
	}
	if _, res := post(t, ts, token, kill("2026-12-18T10:00:00Z")); res["kills_added"] != float64(1) {
		t.Fatalf("add: %v", res)
	}
	// Правка времени на +3 мин (внутри окна дедупликации): это обновление, а не дубль и не вторая запись.
	if _, res := post(t, ts, token, kill("2026-12-18T10:03:00Z")); res["kills_updated"] != float64(1) {
		t.Fatalf("edit: %v", res)
	}
	// Повтор той же правки идемпотентен.
	if _, res := post(t, ts, token, kill("2026-12-18T10:03:00Z")); res["kills_duplicate"] != float64(1) || res["kills_updated"] != float64(0) {
		t.Fatalf("repeat edit: %v", res)
	}
	resp, err := http.Get(ts.URL + "/api/v1/bosses/1/kills")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out struct {
		Kills []struct {
			KilledAt time.Time `json:"killed_at"`
		} `json:"kills"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&out)
	if len(out.Kills) != 1 || !out.Kills[0].KilledAt.Equal(time.Date(2026, 12, 18, 10, 3, 0, 0, time.UTC)) {
		t.Fatalf("history after edit: %+v", out.Kills)
	}
}

func TestDeleteKill(t *testing.T) {
	now := time.Date(2026, 12, 18, 12, 0, 0, 0, time.UTC)
	ts := newServer(t, now)
	body := `{"bosses":[{"name":"Баюм"}],"kills":[
	  {"boss":"Баюм","killed_at":"2026-12-18T01:00:00Z","external_id":"old"},
	  {"boss":"Баюм","killed_at":"2026-12-18T09:00:00Z","external_id":"new"}]}`
	if _, res := post(t, ts, token, body); res["kills_added"] != float64(2) {
		t.Fatalf("add: %v", res)
	}
	// Удаление посреди пачки без kills + неизвестный ключ (игнорируется) + повтор (идемпотентно).
	del := `{"deleted":["new","nope"]}`
	if _, res := post(t, ts, token, del); res["kills_deleted"] != float64(1) {
		t.Fatalf("delete: %v", res)
	}
	if _, res := post(t, ts, token, del); res["kills_deleted"] != float64(0) {
		t.Fatalf("repeat delete: %v", res)
	}
	resp, err := http.Get(ts.URL + "/api/v1/bosses")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var bosses []struct {
		LastKill struct {
			KilledAt time.Time `json:"killed_at"`
		} `json:"last_kill"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&bosses)
	if len(bosses) != 1 || bosses[0].LastKill.KilledAt.Hour() != 1 {
		t.Fatalf("last kill must fall back to the older one: %+v", bosses)
	}
}

func postTo(t *testing.T, ts *httptest.Server, path, body string) map[string]any {
	t.Helper()
	req, _ := http.NewRequest("POST", ts.URL+path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&out)
	if resp.StatusCode != 200 {
		t.Fatalf("%s: %d %v", path, resp.StatusCode, out)
	}
	return out
}

func TestReconcileMirrorsTracker(t *testing.T) {
	now := time.Date(2026, 12, 18, 12, 0, 0, 0, time.UTC)
	ts := newServer(t, now)
	postTo(t, ts, "/api/v1/ingest", `{"bosses":[{"name":"Баюм","l2c_id":29020,"l2c_game":"essence"},{"name":"Лишний"},{"name":"Антарас"}],
	  "kills":[{"boss":"Баюм","killed_at":"2026-12-18T01:00:00Z","external_id":"keep"},
	           {"boss":"Баюм","killed_at":"2026-12-18T05:00:00Z","external_id":"ghost"},
	           {"boss":"Антарас","killed_at":"2026-12-18T03:00:00Z","external_id":"keep2"}]}`)

	// Трекер знает только keep, keep2 и босса Баюм/Антарас: «призрак» и «Лишний» должны исчезнуть.
	res := postTo(t, ts, "/api/v1/reconcile", `{"kills":["keep","keep2"],"bosses":["баюм","Антарас"]}`)
	if res["kills_deleted"] != float64(1) || res["bosses_deleted"] != float64(1) {
		t.Fatalf("reconcile: %v", res)
	}
	// Повтор ничего не меняет.
	res = postTo(t, ts, "/api/v1/reconcile", `{"kills":["keep","keep2"],"bosses":["Баюм","Антарас"]}`)
	if res["kills_deleted"] != float64(0) || res["bosses_deleted"] != float64(0) {
		t.Fatalf("repeat reconcile: %v", res)
	}

	resp, err := http.Get(ts.URL + "/api/v1/bosses")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var bosses []struct {
		Name    string `json:"name"`
		L2CID   *int64 `json:"l2c_id"`
		L2CGame string `json:"l2c_game"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&bosses)
	if len(bosses) != 2 {
		t.Fatalf("want 2 bosses, got %+v", bosses)
	}
	for _, b := range bosses {
		if b.Name == "Баюм" && (b.L2CID == nil || *b.L2CID != 29020 || b.L2CGame != "essence") {
			t.Fatalf("l2c fields lost: %+v", b)
		}
		if b.Name == "Антарас" && b.L2CGame != "main" {
			t.Fatalf("default game must be main: %+v", b)
		}
	}
	// Ошибочный l2c_id отклоняется, остальное принимается.
	r := postTo(t, ts, "/api/v1/ingest", `{"bosses":[{"name":"Плохой","l2c_id":-5}]}`)
	if len(r["rejected"].([]any)) != 1 {
		t.Fatalf("l2c_id validation: %v", r)
	}
}

func TestStaticFront(t *testing.T) {
	ts := newServer(t, time.Now())
	for path, ctype := range map[string]string{"/": "text/html", "/app.js": "javascript", "/app.css": "text/css"} {
		resp, err := http.Get(ts.URL + path)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != 200 || !strings.Contains(resp.Header.Get("Content-Type"), ctype) {
			t.Errorf("%s: %d %q", path, resp.StatusCode, resp.Header.Get("Content-Type"))
		}
	}
}

func TestIngestFlow(t *testing.T) {
	now := time.Date(2026, 12, 18, 12, 0, 0, 0, time.UTC)
	ts := newServer(t, now)

	body := `{
	  "bosses":[{"name":"Вампир","aliases":["Vampire"],"respawn_min_hours":6,"respawn_max_hours":8,"is_active":true}],
	  "kills":[{"boss":"vampire","killed_at":"2026-12-18T10:00:00+00:00","external_id":"v|1","last_hp_pct":1.5,"source":"auto"}]
	}`

	if code, _ := post(t, ts, "", body); code != 401 {
		t.Fatalf("no token: want 401, got %d", code)
	}
	if code, _ := post(t, ts, "wrong-wrong-wrong-wrong", body); code != 401 {
		t.Fatalf("bad token: want 401, got %d", code)
	}

	code, res := post(t, ts, token, body)
	if code != 200 || res["kills_added"] != float64(1) {
		t.Fatalf("first ingest: %d %v", code, res)
	}
	// Повтор той же пачки — идемпотентен.
	code, res = post(t, ts, token, body)
	if code != 200 || res["kills_added"] != float64(0) || res["kills_duplicate"] != float64(1) {
		t.Fatalf("repeat ingest: %d %v", code, res)
	}
	// Та же смерть, увиденная другим окном (другой external_id, +2 мин) — дубль по окну.
	dup := `{"kills":[{"boss":"Вампир","killed_at":"2026-12-18T10:02:00Z","external_id":"v|2"}]}`
	if _, res = post(t, ts, token, dup); res["kills_duplicate"] != float64(1) {
		t.Fatalf("window dedupe: %v", res)
	}
	// Неизвестный босс и смерть из будущего отклоняются, остальное принимается.
	bad := `{"kills":[{"boss":"Nope","killed_at":"2026-12-18T10:00:00Z","external_id":"x"},
	                  {"boss":"Вампир","killed_at":"2027-01-01T00:00:00Z","external_id":"y"}]}`
	if _, res = post(t, ts, token, bad); len(res["rejected"].([]any)) != 2 {
		t.Fatalf("rejections: %v", res)
	}

	resp, err := http.Get(ts.URL + "/api/v1/bosses")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var bosses []map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&bosses)
	if len(bosses) != 1 || bosses[0]["state"] != "waiting" {
		// смерть в 10:00, окно 16:00–18:00, сейчас 12:00 → ждём
		t.Fatalf("bosses: %v", bosses)
	}
}

func TestBossImage(t *testing.T) {
	ts := newServer(t, time.Date(2026, 12, 18, 12, 0, 0, 0, time.UTC))
	postTo(t, ts, "/api/v1/ingest", `{"bosses":[{"name":"Баюм"}]}`)

	var buf bytes.Buffer
	if err := png.Encode(&buf, image.NewRGBA(image.Rect(0, 0, 4, 4))); err != nil {
		t.Fatal(err)
	}
	upload := func(boss string, body []byte, auth bool) (int, map[string]any) {
		req, _ := http.NewRequest("POST", ts.URL+"/api/v1/boss-image?boss="+url.QueryEscape(boss), bytes.NewReader(body))
		if auth {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return resp.StatusCode, out
	}

	if code, _ := upload("Баюм", buf.Bytes(), false); code != 401 {
		t.Fatalf("no auth: %d", code)
	}
	if code, out := upload("Баюм", buf.Bytes(), true); code != 200 || out["changed"] != true {
		t.Fatalf("save: %d %v", code, out)
	}
	if _, out := upload("баюм", buf.Bytes(), true); out["changed"] != false {
		t.Fatalf("same image must be unchanged: %v", out)
	}
	if code, _ := upload("Нет такого", buf.Bytes(), true); code != 404 {
		t.Fatalf("unknown boss: %d", code)
	}
	svg := []byte(`<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>`)
	if code, _ := upload("Баюм", svg, true); code != 400 {
		t.Fatalf("svg must be rejected: %d", code)
	}
	if code, _ := upload("Баюм", bytes.Repeat([]byte{0}, domain.MaxImageBytes+10), true); code == 200 {
		t.Fatal("oversized image accepted")
	}

	resp, err := http.Get(ts.URL + "/api/v1/bosses")
	if err != nil {
		t.Fatal(err)
	}
	var list []struct {
		Image string `json:"image"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&list)
	resp.Body.Close()
	if len(list) != 1 || !strings.HasPrefix(list[0].Image, "/api/v1/bosses/1/image?v=") {
		t.Fatalf("boss list must expose image url: %+v", list)
	}

	resp, err = http.Get(ts.URL + list[0].Image)
	if err != nil {
		t.Fatal(err)
	}
	got, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 || resp.Header.Get("Content-Type") != "image/png" || !bytes.Equal(got, buf.Bytes()) {
		t.Fatalf("image: %d %q", resp.StatusCode, resp.Header.Get("Content-Type"))
	}
	req, _ := http.NewRequest("GET", ts.URL+list[0].Image, nil)
	req.Header.Set("If-None-Match", resp.Header.Get("ETag"))
	resp2, _ := http.DefaultClient.Do(req)
	resp2.Body.Close()
	if resp2.StatusCode != 304 {
		t.Fatalf("etag: %d", resp2.StatusCode)
	}

	// Удаление босса при зеркалировании уносит и картинку.
	postTo(t, ts, "/api/v1/reconcile", `{"kills":[],"bosses":[]}`)
	resp3, _ := http.Get(ts.URL + "/api/v1/bosses/1/image")
	resp3.Body.Close()
	if resp3.StatusCode != 404 {
		t.Fatalf("image of deleted boss: %d", resp3.StatusCode)
	}
}

func TestReconcileImages(t *testing.T) {
	ts := newServer(t, time.Date(2026, 12, 18, 12, 0, 0, 0, time.UTC))
	postTo(t, ts, "/api/v1/ingest", `{"bosses":[{"name":"Баюм"},{"name":"Антарас"}],
	  "kills":[{"boss":"Баюм","killed_at":"2026-12-18T01:00:00Z","external_id":"a"},
	           {"boss":"Антарас","killed_at":"2026-12-18T02:00:00Z","external_id":"b"}]}`)
	var buf bytes.Buffer
	_ = png.Encode(&buf, image.NewRGBA(image.Rect(0, 0, 4, 4)))
	for _, name := range []string{"Баюм", "Антарас"} {
		req, _ := http.NewRequest("POST", ts.URL+"/api/v1/boss-image?boss="+url.QueryEscape(name), bytes.NewReader(buf.Bytes()))
		req.Header.Set("Authorization", "Bearer "+token)
		resp, err := http.DefaultClient.Do(req)
		if err != nil || resp.StatusCode != 200 {
			t.Fatalf("upload %s: %v", name, err)
		}
		resp.Body.Close()
	}
	status := func(id int) int {
		resp, _ := http.Get(ts.URL + "/api/v1/bosses/" + strconv.Itoa(id) + "/image")
		resp.Body.Close()
		return resp.StatusCode
	}
	// Поле images не передано (старый трекер) — картинки не трогаем.
	if res := postTo(t, ts, "/api/v1/reconcile", `{"kills":["a","b"],"bosses":["Баюм","Антарас"]}`); res["images_deleted"] != float64(0) {
		t.Fatalf("images must be untouched without the field: %v", res)
	}
	if status(1) != 200 || status(2) != 200 {
		t.Fatal("images lost")
	}
	// В трекере картинка есть только у Баюма: у Антараса удаляется, босс остаётся.
	if res := postTo(t, ts, "/api/v1/reconcile", `{"kills":["a","b"],"bosses":["Баюм","Антарас"],"images":["баюм"]}`); res["images_deleted"] != float64(1) {
		t.Fatalf("reconcile images: %v", res)
	}
	if status(1) != 200 || status(2) != 404 {
		t.Fatalf("want Баюм kept, Антарас removed: %d %d", status(1), status(2))
	}
	// Пустой список — картинок нет ни у кого.
	if res := postTo(t, ts, "/api/v1/reconcile", `{"kills":["a","b"],"bosses":["Баюм","Антарас"],"images":[]}`); res["images_deleted"] != float64(1) {
		t.Fatalf("empty images list: %v", res)
	}
	if status(1) != 404 {
		t.Fatal("image must be gone")
	}
}
