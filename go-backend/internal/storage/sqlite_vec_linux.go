package storage

/*
// Some sqlite-vec builds leave sqrt/sqrtf to the host process. Retain libm
// in the dynamic dependency list even when the Go code does not use it.
#cgo LDFLAGS: -Wl,--no-as-needed -lm -Wl,--as-needed
*/
import "C"
