Name:           mx230-linux-throttle
Version:        0.7.0
Release:        1%{?dist}
Summary:        Thermal throttling daemon and curses TUI monitor for NVIDIA GeForce MX230
License:        MIT
URL:            https://github.com/tasmirz/mx230-linux-throttle
Source0:        %{url}/archive/refs/tags/v%{version}.tar.gz
BuildArch:      noarch

Requires:       python3 >= 3.9
Recommends:     systemd
Suggests:       xorg-x11-drv-nvidia

%{?systemd_requires}

%description
Pure Python 3 standard-library thermal throttling daemon, systemd service, and
flicker-free curses TUI monitor tuned for NVIDIA GeForce MX230 GPUs on Linux.
Ramps graphics clocks down starting at 80 C, applies hard GR/MEM clamping and
compute process duty cycling at 90 C, and pauses compute jobs at >= 94 C with
automatic SIGSTOP/SIGCONT fallback when unprivileged.

%prep
%autosetup

%check
python3 -m unittest discover -s tests -v

%install
make DESTDIR=%{buildroot} PREFIX=/usr UNITDIR=%{_unitdir} install

%post
%systemd_post gpu-throttle.service

%preun
%systemd_preun gpu-throttle.service
if [ "$1" -eq 0 ] && command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi -i 0 -rgc 2>/dev/null || true
    nvidia-smi -i 0 -rmc 2>/dev/null || true
fi

%postun
%systemd_postun_with_restart gpu-throttle.service

%files
%license LICENSE
%doc README.md
%config(noreplace) %{_sysconfdir}/gpu-throttle/gpu-throttle.conf
%{_bindir}/gpu-throttle-daemon
%{_bindir}/gpu-throttle-monitor
%{_unitdir}/gpu-throttle.service

%changelog
* Mon Dec 21 2026 tasmirz <https://github.com/tasmirz> - 0.7.0-1
- Add htop-style click/tap column sorting and GPU / GPU+CPU process list in TUI
- Add scripts/reinstall_package.sh and make reinstall-pkg target

* Mon Dec 21 2026 tasmirz <https://github.com/tasmirz> - 0.6.0-1
- Add thermald effectiveness verification in --doctor diagnostics
- Add optional user-enableable CPU thermal throttling (intel_pstate/cpufreq + optional RAPL)
- Add live TUI [c] CPU throttle toggle and status readout

* Mon Dec 21 2026 tasmirz <https://github.com/tasmirz> - 0.5.0-1
- Reorganize systemd units under packaging/systemd/
- Add interactive Makefile hub, scripts/detect.sh, and scripts/menu.sh
- Add --auto and --openrc install modes

* Mon Dec 21 2026 tasmirz <https://github.com/tasmirz> - 0.2.0-1
- Cross-distro packaging: Arch PKGBUILD, Debian .deb, Fedora/RHEL RPM spec, OpenRC, Nix flake, Makefile
- v0.1.0 thermal daemon, systemd units, and curses TUI monitor
