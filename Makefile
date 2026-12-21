PREFIX     ?= /usr/local
BINDIR     ?= $(PREFIX)/bin
SYSCONFDIR ?= /etc
UNITDIR    ?= /usr/lib/systemd/system
DATAROOT   ?= $(PREFIX)/share
DESTDIR    ?=
VERSION    := $(shell tr -d '[:space:]' < VERSION)

.PHONY: all help detect menu install install-auto install-system install-user \
        uninstall uninstall-purge reinstall-pkg build deb arch rpm monitor doctor status check test clean

all:
	@if [ -t 0 ]; then \
		./scripts/menu.sh; \
	else \
		$(MAKE) --no-print-directory help; \
		echo ""; \
		./scripts/detect.sh; \
	fi

help:
	@echo "mx230-linux-throttle v$(VERSION) — Makefile targets"
	@echo ""
	@echo "Interactive & Detection:"
	@echo "  make                  Launch interactive setup hub (TTY) or print help + detect"
	@echo "  make menu             Launch interactive setup hub"
	@echo "  make detect           Show detected distro, package manager, init system, GPU"
	@echo ""
	@echo "Installation:"
	@echo "  make install          Standard FHS install (supports DESTDIR, PREFIX, UNITDIR)"
	@echo "  make install-auto     Auto-detect init/privilege mode and install"
	@echo "  make install-system   System/multi-user install (requires root; clock clamping)"
	@echo "  make install-user     User/single-user install (no root; UID-scoped fallback)"
	@echo "  make uninstall        Remove installed files (or universal uninstall if no DESTDIR)"
	@echo "  make uninstall-purge  Remove everything including configs, logs, and state"
	@echo "  make reinstall-pkg    Uninstall existing install & reinstall as native distro package"
	@echo ""
	@echo "Packaging:"
	@echo "  make build            Auto-build packages supported by installed host tools"
	@echo "  make deb              Build Debian/Ubuntu .deb package in dist/"
	@echo "  make arch             Build Arch Linux .pkg.tar.zst package"
	@echo "  make rpm              Build Fedora/RHEL .rpm package (requires rpmbuild)"
	@echo ""
	@echo "Runtime & Diagnostics:"
	@echo "  make monitor          Launch live curses TUI monitor"
	@echo "  make doctor           Run backend & nvidia-smi diagnostics"
	@echo "  make status           Show service status, logs, and telemetry snapshot"
	@echo "  make check            Check runtime dependencies"
	@echo "  make test             Run unit tests and shell syntax checks"
	@echo "  make clean            Remove build/dist artifacts"

detect:
	./scripts/detect.sh

menu:
	./scripts/menu.sh

install:
	install -d "$(DESTDIR)$(BINDIR)"
	install -d "$(DESTDIR)$(SYSCONFDIR)/gpu-throttle"
	install -d "$(DESTDIR)$(UNITDIR)"
	install -d "$(DESTDIR)$(DATAROOT)/licenses/mx230-linux-throttle"
	install -d "$(DESTDIR)$(DATAROOT)/doc/mx230-linux-throttle"
	install -m 0755 src/gpu_throttle_daemon.py "$(DESTDIR)$(BINDIR)/gpu-throttle-daemon"
	install -m 0755 src/gpu_monitor.py "$(DESTDIR)$(BINDIR)/gpu-throttle-monitor"
	install -m 0644 config/gpu-throttle.conf "$(DESTDIR)$(SYSCONFDIR)/gpu-throttle/gpu-throttle.conf"
	sed "s|/usr/local/bin|$(BINDIR)|g" packaging/systemd/gpu-throttle.service > "$(DESTDIR)$(UNITDIR)/gpu-throttle.service"
	chmod 0644 "$(DESTDIR)$(UNITDIR)/gpu-throttle.service"
	install -m 0644 LICENSE "$(DESTDIR)$(DATAROOT)/licenses/mx230-linux-throttle/LICENSE"
	install -m 0644 README.md "$(DESTDIR)$(DATAROOT)/doc/mx230-linux-throttle/README.md"

install-auto:
	./scripts/install.sh --auto

install-system:
	./scripts/install.sh --system

install-user:
	./scripts/install.sh --user

uninstall:
	@if [ -n "$(DESTDIR)" ]; then \
		rm -f "$(DESTDIR)$(BINDIR)/gpu-throttle-daemon"; \
		rm -f "$(DESTDIR)$(BINDIR)/gpu-throttle-monitor"; \
		rm -f "$(DESTDIR)$(UNITDIR)/gpu-throttle.service"; \
		rm -rf "$(DESTDIR)$(DATAROOT)/licenses/mx230-linux-throttle"; \
		rm -rf "$(DESTDIR)$(DATAROOT)/doc/mx230-linux-throttle"; \
		echo "Removed staged files under $(DESTDIR) (preserved $(SYSCONFDIR)/gpu-throttle/gpu-throttle.conf)."; \
	else \
		./scripts/uninstall.sh --auto; \
	fi

uninstall-purge:
	./scripts/uninstall.sh --auto --purge

reinstall-pkg:
	./scripts/reinstall_package.sh

build:
	@built=0; \
	if command -v dpkg-deb >/dev/null 2>&1; then \
		echo "Building Debian package (.deb)..."; \
		./packaging/deb/build_deb.sh; \
		built=1; \
	fi; \
	if command -v makepkg >/dev/null 2>&1; then \
		echo "Building Arch package (.pkg.tar.zst)..."; \
		mkdir -p dist; \
		tmp_dir="$$(mktemp -d)"; \
		trap 'rm -rf "$$tmp_dir"' EXIT; \
		tar -czf "$$tmp_dir/mx230-linux-throttle-$(VERSION).tar.gz" \
			--exclude=.git --exclude=dist --exclude=build --exclude='__pycache__' \
			--transform "s,^\.,mx230-linux-throttle-$(VERSION)," .; \
		cp packaging/arch/PKGBUILD packaging/arch/mx230-linux-throttle.install "$$tmp_dir/"; \
		sed -i "s|^source=.*|source=(\"mx230-linux-throttle-$(VERSION).tar.gz\")|" "$$tmp_dir/PKGBUILD"; \
		(cd "$$tmp_dir" && makepkg -f --noconfirm); \
		cp "$$tmp_dir"/*.pkg.tar.* dist/; \
		echo "Built Arch package in dist/"; \
		built=1; \
	fi; \
	if command -v rpmbuild >/dev/null 2>&1; then \
		echo "Building RPM package..."; \
		$(MAKE) --no-print-directory rpm; \
		built=1; \
	fi; \
	if [ "$$built" -eq 0 ]; then \
		echo "No package build tools found (dpkg-deb / makepkg / rpmbuild)."; \
		exit 1; \
	fi

deb:
	./packaging/deb/build_deb.sh

arch:
	cd packaging/arch && makepkg -sf

rpm:
	@if ! command -v rpmbuild >/dev/null 2>&1; then \
		echo "Error: rpmbuild not found (install rpm-build / rpm)." >&2; \
		exit 1; \
	fi
	@tmp_tar="$$(mktemp --suffix=.tar.gz)"; \
	trap 'rm -f "$$tmp_tar"' EXIT; \
	tar -czf "$$tmp_tar" \
		--exclude=.git --exclude=dist --exclude=build --exclude='__pycache__' \
		--transform "s,^\.,mx230-linux-throttle-$(VERSION)," .; \
	rpmbuild -ta "$$tmp_tar"

monitor:
	@if command -v gpu-throttle-monitor >/dev/null 2>&1; then \
		exec gpu-throttle-monitor; \
	else \
		exec python3 src/gpu_monitor.py; \
	fi

doctor:
	./scripts/doctor.sh

status:
	./scripts/status.sh

check:
	./scripts/check_deps.sh

test:
	python3 -m unittest discover -s tests -v
	bash -n scripts/*.sh packaging/deb/*.sh

clean:
	rm -rf dist build *.pkg.tar.* *.deb packaging/arch/pkg packaging/arch/src packaging/arch/*.tar.gz packaging/arch/*.pkg.tar.*
