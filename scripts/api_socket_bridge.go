// Bridge a loopback TCP port in an offline container to a mounted Unix socket.
// Bytes are copied without parsing, so TLS and client retry behavior stay intact.
package main

import (
	"flag"
	"fmt"
	"io"
	"net"
	"os"
)

type closeWriter interface {
	CloseWrite() error
}

func copyHalf(destination net.Conn, source net.Conn, done chan<- struct{}) {
	_, _ = io.Copy(destination, source)
	if writer, ok := destination.(closeWriter); ok {
		_ = writer.CloseWrite()
	}
	done <- struct{}{}
}

func handle(client net.Conn, socketPath string) {
	defer client.Close()
	tunnel, err := net.Dial("unix", socketPath)
	if err != nil {
		fmt.Fprintln(os.Stderr, "cannot connect to the API tunnel socket")
		return
	}
	defer tunnel.Close()

	done := make(chan struct{}, 2)
	go copyHalf(tunnel, client, done)
	go copyHalf(client, tunnel, done)
	<-done
	<-done
}

func main() {
	socketPath := flag.String("socket", "", "mounted Unix socket")
	listenPort := flag.Int("listen-port", 0, "container loopback TCP port")
	flag.Parse()
	if *socketPath == "" || *listenPort < 1 || *listenPort > 65535 {
		flag.Usage()
		os.Exit(2)
	}

	listener, err := net.Listen(
		"tcp4", net.JoinHostPort("localhost", fmt.Sprintf("%d", *listenPort)),
	)
	if err != nil {
		fmt.Fprintln(os.Stderr, "cannot start the API loopback bridge")
		os.Exit(1)
	}
	defer listener.Close()
	fmt.Fprintln(os.Stderr, "API socket bridge ready")

	for {
		client, err := listener.Accept()
		if err != nil {
			fmt.Fprintln(os.Stderr, "API socket bridge stopped")
			os.Exit(1)
		}
		go handle(client, *socketPath)
	}
}
