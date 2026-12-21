{
  description = "Thermal throttling daemon, systemd service, and curses TUI monitor for NVIDIA GeForce MX230 on Linux";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      supportedSystems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = nixpkgs.lib.genAttrs supportedSystems;
    in {
      packages = forAllSystems (system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in {
          default = pkgs.stdenvNoCC.mkDerivation {
            pname = "mx230-linux-throttle";
            version = "0.2.0";
            src = self;
            nativeBuildInputs = [ pkgs.python3 ];
            dontBuild = true;
            installPhase = ''
              runHook preInstall
              make DESTDIR="$out" PREFIX="" UNITDIR="/lib/systemd/system" install
              substituteInPlace "$out/lib/systemd/system/gpu-throttle.service" \
                --replace-fail "/usr/bin/python3" "${pkgs.python3}/bin/python3" \
                --replace-fail "/bin/gpu-throttle-daemon" "$out/bin/gpu-throttle-daemon"
              runHook postInstall
            '';
            meta = with pkgs.lib; {
              description = "Thermal throttling daemon and curses TUI monitor for NVIDIA GeForce MX230";
              homepage = "https://github.com/tasmirz/mx230-linux-throttle";
              license = licenses.mit;
              platforms = platforms.linux;
              mainProgram = "gpu-throttle-monitor";
            };
          };
        });

      nixosModules.default = { config, lib, pkgs, ... }:
        let
          cfg = config.services.mx230Throttle;
          pkg = self.packages.${pkgs.system}.default;
        in {
          options.services.mx230Throttle = {
            enable = lib.mkEnableOption "NVIDIA GeForce MX230 thermal throttling daemon";
            configFile = lib.mkOption {
              type = lib.types.path;
              default = "${pkg}/etc/gpu-throttle/gpu-throttle.conf";
              description = "Path to gpu-throttle.conf.";
            };
          };

          config = lib.mkIf cfg.enable {
            environment.systemPackages = [ pkg ];
            systemd.services.gpu-throttle = {
              description = "NVIDIA GeForce MX230 Thermal Throttling Daemon";
              wantedBy = [ "multi-user.target" ];
              after = [ "multi-user.target" ];
              path = [ config.hardware.nvidia.package.bin pkgs.coreutils ];
              serviceConfig = {
                Type = "simple";
                ExecStart = "${pkgs.python3}/bin/python3 ${pkg}/bin/gpu-throttle-daemon --config ${cfg.configFile}";
                ExecStopPost = [
                  "-${config.hardware.nvidia.package.bin}/bin/nvidia-smi -i 0 -rgc"
                  "-${config.hardware.nvidia.package.bin}/bin/nvidia-smi -i 0 -rmc"
                ];
                Restart = "on-failure";
                RestartSec = 5;
                RuntimeDirectory = "gpu-throttle";
                LogsDirectory = "gpu-throttle";
              };
            };
          };
        };
    };
}
