package domain

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"net/http"
)

var ErrImageNotFound = errors.New("image not found")

// MaxImageBytes — предел размера картинки босса.
const MaxImageBytes = 1 << 20

// BossImage — портрет босса. Принимаем только растровые форматы: SVG мог бы нести скрипты.
type BossImage struct {
	ContentType string
	Data        []byte
	Version     string // короткий хэш содержимого: ключ кэша в браузере и признак «картинка не менялась»
}

var allowedImageTypes = map[string]bool{"image/png": true, "image/jpeg": true, "image/gif": true, "image/webp": true}

// NewBossImage проверяет размер и тип по содержимому (а не по заявленному клиентом).
func NewBossImage(data []byte) (BossImage, error) {
	if len(data) == 0 || len(data) > MaxImageBytes {
		return BossImage{}, errors.Join(ErrInvalid, errors.New("image size must be 1..1048576 bytes"))
	}
	ct := http.DetectContentType(data)
	if !allowedImageTypes[ct] {
		return BossImage{}, errors.Join(ErrInvalid, errors.New("image must be png, jpeg, gif or webp"))
	}
	sum := sha256.Sum256(data)
	return BossImage{ContentType: ct, Data: data, Version: hex.EncodeToString(sum[:6])}, nil
}
