package main

// The Mac's network-change feed: a PF_ROUTE socket, the kernel routing
// messages SCNetworkReachability itself is built on, without cgo. An address
// coming or going, or an interface going up or down, is a network change
// (joining another Wi-Fi, a cable, a VPN); the per-host routes the kernel
// clones all the time are not, so RTM_ADD and friends are left out.

import (
	"fmt"

	"golang.org/x/sys/unix"
)

func watchNetwork(changed func(string)) {
	fd, err := unix.Socket(unix.AF_ROUTE, unix.SOCK_RAW, unix.AF_UNSPEC)
	if err != nil {
		return
	}
	defer unix.Close(fd)
	buf := make([]byte, 64<<10)
	for {
		n, err := unix.Read(fd, buf)
		if err != nil {
			if err == unix.EINTR || err == unix.ENOBUFS {
				continue
			}
			return
		}
		for b := buf[:n]; len(b) >= 4; {
			l := int(b[0]) | int(b[1])<<8
			if l < 4 || l > len(b) {
				break
			}
			switch t := b[3]; t {
			case unix.RTM_NEWADDR, unix.RTM_DELADDR, unix.RTM_IFINFO:
				changed(fmt.Sprintf("route message %d", t))
			}
			b = b[l:]
		}
	}
}
