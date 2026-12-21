PREFIX     ?= /usr/local
BINDIR     ?= $(PREFIX)/bin
SYSCONFDIR ?= /etc
UNITDIR    ?= /usr/lib/systemd/system
DATAROOT   ?= $(PREFIX)/share
DESTDIR    ?=

.PHONY: all install uninstall test check doctor deb arch clean

all:
	@echo "Nothing to compile (pure Python 3 stdlib). Run 'make test', 'sudo make install', 'make deb', or 'make arch'."

install:
	install -d "$(DESTDIR)$(BINDIR)"
	install -d "$(DESTDIR)$(SYSCONFDIR)/gpu-throttle"
	install -d "$(DESTDIR)$(UNITDIR)"
	install -d "$(DESTDIR)$(DATAROOT)/licenses/mx230-linux-throttle"
	install -d "$(DESTDIR)$(DATAROOT)/doc/mx230-linux-throttle"
	install -m 0755 src/gpu_throttle_daemon.py "$(DESTDIR)$(BINDIR)/gpu-throttle-daemon"
	install -m 0755 src/gpu_monitor.py "$(DESTDIR)$(BINDIR)/gpu-throttle-monitor"
	install -m 0644 config/gpu-throttle.conf "$(DESTDIR)$(SYSCONFDIR)/gpu-throttle/gpu-throttle.conf"
	sed "s|/usr/local/bin|$(BINDIR)|g" systemd/gpu-throttle.service > "$(DESTDIR)$(UNITDIR)/gpu-throttle.service"
	chmod 0644 "$(DESTDIR)$(UNITDIR)/gpu-throttle.service"
	install -m 0644 LICENSE "$(DESTDIR)$(DATAROOT)/licenses/mx230-linux-throttle/LICENSE"
	install -m 0644 README.md "$(DESTDIR)$(DATAROOT)/doc/mx230-linux-throttle/README.md"

uninstall:
	rm -f "$(DESTDIR)$(BINDIR)/gpu-throttle-daemon"
	rm -f "$(DESTDIR)$(BINDIR)/gpu-throttle-monitor"
	rm -f "$(DESTDIR)$(UNITDIR)/gpu-throttle.service"
	rm -rf "$(DESTDIR)$(DATAROOT)/licenses/mx230-linux-throttle"
	rm -rf "$(DESTDIR)$(DATAROOT)/doc/mx230-linux-throttle"
	@echo "Removed binaries and systemd unit (preserved $(SYSCONFDIR)/gpu-throttle/gpu-throttle.conf)."

test:
	python3 -m unittest discover -s tests -v
	bash -n scripts/*.sh packaging/deb/*.sh

check:
	./scripts/check_deps.sh

doctor:
	./scripts/doctor.sh

deb:
	./packaging/deb/build_deb.sh

arch:
	cd packaging/arch && makepkg -sf

clean:
	rm -rf dist build *.pkg.tar.* *.deb packaging/arch/pkg packaging/arch/src packaging/arch/*.tar.gz packaging/arch/*.pkg.tar.*
