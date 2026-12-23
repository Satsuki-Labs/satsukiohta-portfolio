package visits

import "testing"

func TestVisitorHash(t *testing.T) {
	key := []byte("0123456789abcdef0123456789abcdef")
	otherKey := []byte("fedcba9876543210fedcba9876543210")
	base := visitorHash(key, "10.0.0.1", "Mozilla/5.0")

	t.Run("鍵、IP アドレス、User-Agent が同じなら、同じ値になる", func(t *testing.T) {
		if got := visitorHash(key, "10.0.0.1", "Mozilla/5.0"); got != base {
			t.Errorf("同じ入力なのに値が違う: 1 回目=%x, 2 回目=%x", base, got)
		}
	})

	t.Run("鍵、IP アドレス、User-Agent のどれかが違えば、違う値になる", func(t *testing.T) {
		cases := []struct {
			name string
			got  visitorID
		}{
			{"鍵だけが違う", visitorHash(otherKey, "10.0.0.1", "Mozilla/5.0")},
			{"IP アドレスだけが違う", visitorHash(key, "10.0.0.2", "Mozilla/5.0")},
			{"User-Agent だけが違う", visitorHash(key, "10.0.0.1", "curl/8.5.0")},
		}
		for _, tc := range cases {
			if tc.got == base {
				t.Errorf("%s のに、同じ値になった: %x", tc.name, tc.got)
			}
		}
	})

	t.Run("IP アドレスと User-Agent の境目が違えば、つなげた文字列が同じでも違う値になる", func(t *testing.T) {
		a := visitorHash(key, "10.0.0.1", "23")
		b := visitorHash(key, "10.0.0.12", "3")
		if a == b {
			t.Errorf("境目が違うのに、同じ値になった: %x", a)
		}
	})
}
