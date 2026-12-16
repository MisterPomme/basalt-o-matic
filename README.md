# Basalt-O-Matic

Qt application (PySide6) to manage Basalt under KDE Plasma.

It starts, stops and monitors the basalt service, edits its config, searches
and downloads basalt models from Hugging Face, and updates basalt from GitHub
releases.

## Screenshots

Controller:

![Controller](docs/captures/en/controller.png)

Basalt config:

![Basalt config](docs/captures/en/config.png)

HF models:

![HF models](docs/captures/en/models.png)

Monitor:

![Monitor](docs/captures/en/monitor.png)

Settings:

![Settings](docs/captures/en/settings.png)

Install wizard:

![Install wizard](docs/captures/en/wizard.png)

## Features

- First-install wizard: installs the latest basalt release or points to an
  existing install, generates a default config and tests the port.
- Controller: start, stop and restart services with live logs. Services
  already running outside the app are detected through their port.
- Config: full form for every basalt option plus a JSON editor. Changes are
  saved immediately, with a backup before each write.
- HF models: search basalt-optimized repositories, download with progress,
  cancel and disk space check, dedicated cache, optional HF token.
- Monitor: CPU, RAM and VRAM per service and for the machine, port alerts,
  basalt API state.
- Tray icon colored by service state, with a right-click menu.
- Settings: service paths, close behavior, autostart, restart, reset, basalt
  update from release archives, language (French, English, German, Spanish).
- Single instance: a second launch shows the window of the running instance.

## Download

The AppImage is published on
[GitHub Releases](https://github.com/MisterPomme/basalt-o-matic/releases).
No Python installation required.

## Running from sources

```sh
./run.sh
```

Uses `/usr/bin/python3`, which has PySide6 installed. The `python3` in PATH
may point to another interpreter.

## Building the AppImage

```sh
./build-appimage.sh
```

Produces `dist/Basalt-O-Matic-x86_64.AppImage`. Requires `uv`,
`/usr/bin/python3` with PySide6 and `mksquashfs`.

## Plasma launcher

```sh
./install-desktop.sh
```

Installs the desktop entry and the icon. Re-run it if the project folder
moves.

## Dependencies

Python 3 with PySide6 and requests. `huggingface_hub` is needed for
downloads; it is embedded in the AppImage.

## License

[MIT](LICENSE). © 2026 MisterPomme.
