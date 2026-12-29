# Arch Linux + Niri + DMS Dotfiles

Reproducible, one-command Arch Linux desktop setup built around **Niri** (scrollable-tiling Wayland compositor), **DMS (Dux Modular Shell)**, **SDDM (SilentSDDM)**, **Ghostty**, and **Zsh + Powerlevel10k**.

Inspired by the modular installer architecture of [HyDE](https://github.com/HyDE-Project/HyDE) and the single-command TTY bootstrap experience of [ML4W](https://github.com/mylinuxforwork/dotfiles).

---

## Quick Install (Fresh Arch Linux TTY)

After installing base Arch Linux and creating your sudo user, log in to the TTY and run:

```bash
bash <(curl -sL https://raw.githubusercontent.com/maruf0x01/arch-niri-dotfiles/main/bootstrap.sh)
```

Or clone manually:

```bash
sudo pacman -S --needed git
git clone https://github.com/maruf0x01/arch-niri-dotfiles.git ~/arch-niri-dotfiles
cd ~/arch-niri-dotfiles
./install.sh
```

### Installer Flags

| Flag | Description |
|---|---|
| `./install.sh` | Interactive menu (Full / Core Only / Dotfiles Only) |
| `./install.sh --all` | Non-interactive full install (Core + Optional + Flatpaks + Configs + System) |
| `./install.sh --core-only` | Core Niri + DMS + Zsh + Ghostty + Configs only (skips heavy optional apps) |
| `./install.sh --dotfiles-only` | Restore dotfiles, wallpapers, symlinks & dconf only |
| `./install.sh --no-flatpak` | Skip Flatpak apps |
| `./install.sh --no-wallpapers` | Skip downloading the 2.6 GB Wallpaper & Live Wallpaper release pack |
| `./install.sh --dry-run` | Preview every action without modifying your system |

---

## What's Included

- **Desktop & Shell:** `niri`, `dux-shell` (DMS), `dux-gop`, `dsearch-bin`, `dankcalendar-bin`, `xwayland-satellite`, `matugen`, `awww`, `cliphist`, `grim`, `slurp`, `cava`
- **Terminal & Shell:** `ghostty` (with `fastfetch` startup), `zsh` + Oh My Zsh + `powerlevel10k` + `zsh-autosuggestions` + `zsh-syntax-highlighting` + `fzf-tab` + `zoxide`
- **Themes & Fonts:** Dynamic DMS Material colors (`gtk-3.0`, `gtk-4.0`, `qt6ct`, `ghostty`, `kitty`, `alacritty`, `nvim`), Bangla `fontconfig`, Nerd Fonts, `SilentSDDM` login screen
- **DMS Plugins:** Automatically restored from `dotfiles/.config/dms/plugins.lock.json` via `dms plugins restore`
- **System Tweaks:**
  - Magic SysRq enabled (`/etc/sysctl.d/99-sysrq.conf` → `kernel.sysrq = 1`) for safe emergency reboot (`Alt + PrtSc + R E I S U B`)
  - ZRAM swap (`/etc/systemd/zram-generator.conf`)
  - Waydroid touchpad gesture passthrough (`/etc/udev/rules.d/99-uinput-waydroid.rules` + `~/.local/bin/waydroid-gestures.py`)
- **Optional Apps (`packages/optional*.lst` & `packages/flatpak.lst`):** Browsers, IDEs (`antigravity-ide`, `vscode`), dev toolchains (`nodejs`, `rust`, `jdk`, `dotnet`, `python`), media/recording (`mpv`, `obs-studio`, `kdenlive`, `spotify`, `spotatui`), `waydroid`, `qbittorrent`, `veracrypt`, `remmina`, `timeshift`, Flatpaks (`Discord`, `VLC`)
- **Wallpapers & Live Wallpapers:** Active wallpapers are included in `assets/wallpapers/`; the full `~/Pictures/Wallpaper` (~1.9 GB) and `~/Pictures/Live Wallpapers` (~734 MB) collection is hosted on [GitHub Releases (`wallpapers-v1`)](https://github.com/maruf0x01/arch-niri-dotfiles/releases/tag/wallpapers-v1) and automatically downloaded by `install.sh` (skip anytime with `--no-wallpapers`).

---

## Repository Structure

```text
.
├── bootstrap.sh            # Single-command TTY bootstrapper
├── install.sh              # Modular interactive / automated installer
├── sync.sh                 # Sync live system configs back to repo (with secret sanitization)
├── packages/
│   ├── core.lst            # Essential official Arch packages
│   ├── core-aur.lst        # Essential AUR packages
│   ├── optional.lst        # Optional official Arch packages
│   ├── optional-aur.lst    # Optional AUR packages
│   └── flatpak.lst         # Optional Flathub apps
├── scripts/
│   ├── lib.sh              # Shared helpers, backup & __HOME__ expansion
│   ├── 01-aur.sh           # Pacman tweaks & yay-bin install
│   ├── 02-packages.sh      # Pacman, AUR & Flatpak installation
│   ├── 03-dotfiles.sh      # Backup + restore configs, wallpapers, symlinks & dconf
│   ├── 04-system.sh        # /etc configs, groups & SilentSDDM theme
│   ├── 05-services.sh      # System & user systemd services
│   └── 06-shell-plugins.sh # Oh My Zsh, P10k, DMS plugins, lyrics-on-panel & fonts
├── dotfiles/               # Sanitized user configs (__HOME__ expanded automatically)
├── system/                 # /etc configs & SilentSDDM theme config
└── assets/wallpapers/      # Active desktop & SDDM wallpapers
```

---

## Keeping Your Backup Updated (Manual & Auto 24h)

An automatic **24-hour systemd user timer** (`arch-dotfiles-backup.timer`) is included and enabled by default. Every 24 hours (with `Persistent=true` so missed runs catch up after wake/boot), it runs `auto-backup.sh` to:
1. Sync live configs via `sync.sh` (automatically stripping tokens/secrets and running a secret scan)
2. Skip cleanly if nothing changed or if offline
3. Commit and push updates to GitHub automatically

Check timer status or run an immediate backup anytime:
```bash
systemctl --user status arch-dotfiles-backup.timer
systemctl --user start arch-dotfiles-backup.service
journalctl --user -u arch-dotfiles-backup.service -n 20
```

Or run manually:
```bash
./auto-backup.sh
```
