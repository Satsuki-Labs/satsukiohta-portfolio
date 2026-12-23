package visits

// visitorID は、1 日の中で同じ訪問者かどうかを見分けるための値。
// IP アドレスと User-Agent の代わりに保持する。
type visitorID [16]byte

// visitorHash は、その日の鍵を使って、IP アドレスと User-Agent から visitorID を計算する。
func visitorHash(key []byte, ip, userAgent string) visitorID {
	return visitorID{}
}
