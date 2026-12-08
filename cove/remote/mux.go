package main

// Channels over one byte stream: the link (link.go) and the host's `mux`
// (muxserve.go) speak this over a single `ssh -tt host cove-remote mux`, so
// every attach, ls, kill, upgrade and send for a host shares one ssh
// connection and one handshake. Every frame is
//
//	[type u8][channel u32 big-endian][length u32 big-endian][payload]
//
// A channel is an ordered, flow-controlled byte stream. Each side may have at
// most muxWindow bytes of a channel's data unacknowledged; the receiver grants
// more (mWindow) as its own consumer takes them. So one stalled consumer (an
// attach whose kitty stopped reading) only stalls its own channel, never the
// link, and the receiver's buffer for a channel is bounded by the window.

import (
	"bufio"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"sync"
	"sync/atomic"
	"time"
)

const (
	mOpen   = 1 // link→host json muxOpen; the channel id is the link's choice
	mData   = 2 // bytes
	mClose  = 3 // json muxClosed: no more data either way
	mWindow = 4 // u32: bytes the receiver consumed, the sender may send that many more
	mPing   = 5 // payload echoed in mPong
	mPong   = 6
)

// The host's mux prints this (in place of the bridge's readyMarker) once its
// pty is raw; everything after it is mux frames. The number is the mux
// version, for features added later.
const muxReadyMarker = "\x00COVE-REMOTE-MUX-1\x00"

const (
	muxWindow = 1 << 20
	muxChunk  = 16 << 10 // a big write can't hold the stream for long
)

type muxOpen struct {
	Kind string   `json:"kind"` // "bridge" (the attach protocol) or "exec"
	Cmd  string   `json:"cmd,omitempty"`
	Args []string `json:"args,omitempty"`
}

type muxClosed struct {
	Code   int    `json:"code,omitempty"`
	Err    string `json:"err,omitempty"`
	Stderr string `json:"stderr,omitempty"`
}

type muxConn struct {
	r *bufio.Reader

	wmu sync.Mutex
	w   io.Writer
	hdr [9]byte

	mu     sync.Mutex
	chans  map[uint32]*muxChan
	nextID uint32
	dead   bool
	done   chan struct{}
	err    error

	lastRecv atomic.Int64 // unix nanos
	onOpen   func(ch *muxChan, o muxOpen)
	onPong   func(p []byte)
}

func newMuxConn(r *bufio.Reader, w io.Writer) *muxConn {
	m := &muxConn{r: r, w: w, chans: map[uint32]*muxChan{}, done: make(chan struct{})}
	m.lastRecv.Store(time.Now().UnixNano())
	return m
}

func (m *muxConn) writeFrame(t byte, id uint32, parts ...[]byte) error {
	n := 0
	for _, p := range parts {
		n += len(p)
	}
	m.wmu.Lock()
	defer m.wmu.Unlock()
	m.hdr[0] = t
	binary.BigEndian.PutUint32(m.hdr[1:5], id)
	binary.BigEndian.PutUint32(m.hdr[5:9], uint32(n))
	buf := make([]byte, 0, 9+n)
	buf = append(buf, m.hdr[:]...)
	for _, p := range parts {
		buf = append(buf, p...)
	}
	_, err := m.w.Write(buf)
	return err
}

// run reads frames until the stream ends, then fails every channel.
func (m *muxConn) run() error {
	var hdr [9]byte
	for {
		if _, err := io.ReadFull(m.r, hdr[:]); err != nil {
			m.shut(err)
			return err
		}
		t, id, n := hdr[0], binary.BigEndian.Uint32(hdr[1:5]), binary.BigEndian.Uint32(hdr[5:9])
		if n > maxFrame {
			m.shut(errors.New("mux frame too large"))
			return m.err
		}
		p := make([]byte, n)
		if _, err := io.ReadFull(m.r, p); err != nil {
			m.shut(err)
			return err
		}
		m.lastRecv.Store(time.Now().UnixNano())
		switch t {
		case mPing:
			m.writeFrame(mPong, 0, p)
		case mPong:
			if m.onPong != nil {
				m.onPong(p)
			}
		case mOpen:
			var o muxOpen
			if m.onOpen == nil || json.Unmarshal(p, &o) != nil {
				m.writeFrame(mClose, id, mustJSON(muxClosed{Code: -1, Err: "can't open that"}))
				continue
			}
			ch := m.addChan(id)
			if ch == nil {
				continue
			}
			go m.onOpen(ch, o)
		case mData:
			if ch := m.chan_(id); ch != nil {
				ch.push(p)
			}
		case mWindow:
			if ch := m.chan_(id); ch != nil && len(p) >= 4 {
				ch.grant(int64(binary.BigEndian.Uint32(p)))
			}
		case mClose:
			if ch := m.chan_(id); ch != nil {
				var c muxClosed
				json.Unmarshal(p, &c)
				ch.remoteClosed(c)
			}
		}
	}
}

func mustJSON(v any) []byte {
	b, _ := json.Marshal(v)
	return b
}

func (m *muxConn) shut(err error) {
	m.mu.Lock()
	if m.dead {
		m.mu.Unlock()
		return
	}
	m.dead, m.err = true, err
	chans := m.chans
	m.chans = map[uint32]*muxChan{}
	m.mu.Unlock()
	close(m.done)
	for _, ch := range chans {
		ch.remoteClosed(muxClosed{Code: -1, Err: "link down"})
	}
}

func (m *muxConn) chan_(id uint32) *muxChan {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.chans[id]
}

func (m *muxConn) addChan(id uint32) *muxChan {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.dead || m.chans[id] != nil {
		return nil
	}
	ch := &muxChan{id: id, m: m, credit: muxWindow, gone: make(chan struct{})}
	ch.cond = sync.NewCond(&ch.mu)
	m.chans[id] = ch
	return ch
}

func (m *muxConn) drop(id uint32) {
	m.mu.Lock()
	delete(m.chans, id)
	m.mu.Unlock()
}

// open starts a channel on the host.
func (m *muxConn) open(o muxOpen) (*muxChan, error) {
	m.mu.Lock()
	m.nextID++
	id := m.nextID
	m.mu.Unlock()
	ch := m.addChan(id)
	if ch == nil {
		return nil, errors.New("link down")
	}
	if err := m.writeFrame(mOpen, id, mustJSON(o)); err != nil {
		m.drop(id)
		return nil, err
	}
	return ch, nil
}

func (m *muxConn) channels() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.chans)
}

// muxChan is one channel: an io.ReadWriteCloser.
type muxChan struct {
	id uint32
	m  *muxConn

	mu       sync.Mutex
	cond     *sync.Cond
	in       [][]byte
	inLen    int64
	unacked  int64 // consumed but not yet granted back
	credit   int64 // how much more we may send
	rclosed  bool  // the other side closed
	lclosed  bool  // we closed
	closeMsg muxClosed
	gone     chan struct{} // closed once rclosed
}

func (ch *muxChan) push(p []byte) {
	ch.mu.Lock()
	defer ch.mu.Unlock()
	if ch.rclosed || ch.lclosed {
		return
	}
	if ch.inLen+int64(len(p)) > muxWindow {
		// The sender ignored the window: drop the channel rather than grow.
		go ch.closeWith(muxClosed{Code: -1, Err: "window overrun"})
		return
	}
	ch.in = append(ch.in, p)
	ch.inLen += int64(len(p))
	ch.cond.Broadcast()
}

func (ch *muxChan) grant(n int64) {
	ch.mu.Lock()
	ch.credit += n
	ch.cond.Broadcast()
	ch.mu.Unlock()
}

func (ch *muxChan) remoteClosed(c muxClosed) {
	ch.mu.Lock()
	if !ch.rclosed {
		ch.rclosed, ch.closeMsg = true, c
		close(ch.gone)
	}
	both := ch.lclosed
	ch.cond.Broadcast()
	ch.mu.Unlock()
	if both {
		ch.m.drop(ch.id)
	}
}

func (ch *muxChan) Read(p []byte) (int, error) {
	ch.mu.Lock()
	for len(ch.in) == 0 && !ch.rclosed && !ch.lclosed {
		ch.cond.Wait()
	}
	if len(ch.in) == 0 {
		ch.mu.Unlock()
		return 0, io.EOF
	}
	n := copy(p, ch.in[0])
	if n == len(ch.in[0]) {
		ch.in = ch.in[1:]
	} else {
		ch.in[0] = ch.in[0][n:]
	}
	ch.inLen -= int64(n)
	ch.unacked += int64(n)
	var ack int64
	if ch.unacked >= muxWindow/8 || len(ch.in) == 0 {
		ack, ch.unacked = ch.unacked, 0
	}
	closed := ch.rclosed || ch.lclosed
	ch.mu.Unlock()
	if ack > 0 && !closed {
		var b [4]byte
		binary.BigEndian.PutUint32(b[:], uint32(ack))
		ch.m.writeFrame(mWindow, ch.id, b[:])
	}
	return n, nil
}

func (ch *muxChan) Write(p []byte) (int, error) {
	written := 0
	for len(p) > 0 {
		ch.mu.Lock()
		for ch.credit <= 0 && !ch.rclosed && !ch.lclosed {
			ch.cond.Wait()
		}
		if ch.rclosed || ch.lclosed {
			ch.mu.Unlock()
			return written, io.ErrClosedPipe
		}
		n := int64(len(p))
		n = min(n, ch.credit, muxChunk)
		ch.credit -= n
		ch.mu.Unlock()
		if err := ch.m.writeFrame(mData, ch.id, p[:n]); err != nil {
			return written, err
		}
		written += int(n)
		p = p[n:]
	}
	return written, nil
}

func (ch *muxChan) Close() error { return ch.closeWith(muxClosed{}) }

// closeWith ends the channel both ways, telling the other side c.
func (ch *muxChan) closeWith(c muxClosed) error {
	ch.mu.Lock()
	if ch.lclosed {
		ch.mu.Unlock()
		return nil
	}
	ch.lclosed = true
	tell := !ch.rclosed
	ch.cond.Broadcast()
	ch.mu.Unlock()
	if tell {
		ch.m.writeFrame(mClose, ch.id, mustJSON(c))
	}
	ch.m.drop(ch.id)
	return nil
}

// closed is what the other side said when it closed (after Read hit EOF).
func (ch *muxChan) closed() muxClosed {
	ch.mu.Lock()
	defer ch.mu.Unlock()
	return ch.closeMsg
}
