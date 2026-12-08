package storage

import "testing"

func TestAffectionBucketMatchesLegacyBoundaries(t *testing.T) {
	for input, want := range map[int64]int64{
		-251: -6, -250: -5, -201: -5, -200: -100, -1: -1, 0: 0,
		199: 99, 200: 100, 499: 159, 500: 160, 999: 209, 1000: 210,
		1999: 259, 2000: 260, 2050: 261,
	} {
		if got := affectionBucket(input); got != want {
			t.Errorf("bucket(%d) = %d, want %d", input, got, want)
		}
	}
}
