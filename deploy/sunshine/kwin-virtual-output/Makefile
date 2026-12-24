# kwin-virtual-output: needs a C compiler, wayland-scanner and libwayland-client (Arch: wayland; Debian: libwayland-dev)
PREFIX ?= $(HOME)/.local
PROTO = zkde-screencast-unstable-v1
CFLAGS ?= -O2 -Wall -Wextra

kwin-virtual-output: kwin-virtual-output.c $(PROTO)-client-protocol.h $(PROTO)-protocol.c
	$(CC) $(CFLAGS) -o $@ kwin-virtual-output.c $(PROTO)-protocol.c $(shell pkg-config --cflags --libs wayland-client)

$(PROTO)-client-protocol.h: $(PROTO).xml
	wayland-scanner client-header $< $@

$(PROTO)-protocol.c: $(PROTO).xml
	wayland-scanner private-code $< $@

install: kwin-virtual-output
	install -Dm755 kwin-virtual-output $(PREFIX)/libexec/kwin-virtual-output
	sed "s|@BIN@|$(PREFIX)/libexec/kwin-virtual-output|" kwin-virtual-output.desktop.in > $(HOME)/.local/share/applications/kwin-virtual-output.desktop

clean:
	rm -f kwin-virtual-output $(PROTO)-client-protocol.h $(PROTO)-protocol.c

.PHONY: install clean
