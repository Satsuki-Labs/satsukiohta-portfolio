package visits

import (
	"crypto/hmac"
	"crypto/sha256"
)

// visitorID は、1 日の中で同じ訪問者かどうかを見分けるための値。
// IP アドレスと User-Agent の代わりに保持する。
type visitorID [16]byte

// visitorHash は、その日の鍵を使って、IP アドレスと User-Agent から visitorID を計算する。
func visitorHash(key []byte, ip, userAgent string) visitorID {
	mac := hmac.New(sha256.New, key)
	mac.Write([]byte(ip))
	mac.Write([]byte{0})
	mac.Write([]byte(userAgent))
	return visitorID(mac.Sum(nil)[:16])
}
