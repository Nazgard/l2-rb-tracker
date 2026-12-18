package application

import (
	"context"

	"github.com/doo9/l2-rb-tracker/server/internal/domain"
)

// ImageService — портреты боссов (их присылает трекер, он же главная система).
type ImageService struct {
	Bosses BossRepository
	Images ImageRepository
}

func NewImageService(b BossRepository, i ImageRepository) *ImageService {
	return &ImageService{Bosses: b, Images: i}
}

// Save сохраняет портрет босса по имени. changed=false — такая же картинка уже есть.
func (s *ImageService) Save(ctx context.Context, bossName string, data []byte) (changed bool, err error) {
	img, err := domain.NewBossImage(data)
	if err != nil {
		return false, err
	}
	bosses, err := s.Bosses.List(ctx)
	if err != nil {
		return false, err
	}
	boss, ok := findBoss(bosses, bossName)
	if !ok {
		return false, domain.ErrBossNotFound
	}
	return s.Images.SaveBossImage(ctx, boss.ID, img)
}

// Reconcile оставляет портреты только у перечисленных боссов («трекер — главная система»).
// Вызывается после удаления лишних боссов, поэтому имена, которых на сервере уже нет, просто пропускаются.
func (s *ImageService) Reconcile(ctx context.Context, keepNames []string) (int, error) {
	bosses, err := s.Bosses.List(ctx)
	if err != nil {
		return 0, err
	}
	var keep []int64
	for _, n := range keepNames {
		if b, ok := findBoss(bosses, n); ok {
			keep = append(keep, b.ID)
		}
	}
	return s.Images.DeleteImagesExcept(ctx, keep)
}

func (s *ImageService) Get(ctx context.Context, bossID int64) (domain.BossImage, error) {
	return s.Images.GetBossImage(ctx, bossID)
}
