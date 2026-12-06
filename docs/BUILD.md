# Building Magic 2014

For a normal installation follow the [README steps](../README.md#start-here): put your files in
`input\` and double-click `build.bat`. This page explains what happens underneath.

`build.bat` checks Python, installs the Python packages (Pillow, numpy, xxhash, zstandard) and
runs `install/install.py`, which reads the profile `install/games/mtg14.json`. Its steps
(`--list-steps`); finished steps are recorded in `output/work/.done/` and skipped next time:

1. **verify** — searches `input/` for the Xbox 360 packages (identified by size and SHA-256)
   or loose files, extracts the game and Title Update packages with `tools/stfs_extract.py`
   into the work folder and checks `default.xex`, `default.xexp`, the six WADs and the optional DLC
   by SHA-256.
2. **deps** — `tools/fetch_thirdparty.py` downloads, once and pinned to exact versions:
   the ReXGlue SDK v0.10.0 libraries into `sdk/thirdparty` (keeping this fork's files);
   plume, uam, imgui and reblue-XenosRecomp as published with renut-nx 1.0.0, plus the
   eight files this port changes (`install/thirdparty_overlay/`: the plume deko3d back end,
   a uam fix and XenosRecomp's `shader_common.h`, which gives the second set of blend indices
   a vertex input of its own) and Microsoft's DirectX Shader Compiler v1.9.2607, into
   `deps/app-thirdparty`; and SPIRV-Cross `vulkan-sdk-1.3.296.0` into `deps/SPIRV-Cross`.
   `--thirdparty`, `--spirv-cross-source` and `--sdk` use local copies.
3. **stage** — creates the work tree `output/work/` with `app/`, `tools/`, the dependencies,
   `assets/game_root/` (your game files) and `out/`. Downloaded libraries, user inputs and build
   artifacts are ignored by Git.
4. **icons** — `tools/mtg14_iconos.py` draws the PlayStation and Switch button textures and writes
   the two WAD variants (`mtg14_buttons_ps.bin`, `mtg14_buttons_switch.bin`) from your own textures.
5. **lua** — `install/mtg14_lua.py` pulls seven menu scripts (`.LOB`, compiled Lua) out of your
   WADs and applies the port's operations: the main menu without Xbox Live, achievements and the
   store; the Extras menu without promotions; one press on the title screen; the DLC enumeration with
   only its loading ring; and the Settings menu with Language, Button icons and DLC rows. The result
   goes to `lua/` next to the NRO.
6. **pack** — builds and verifies the asset pack (`game_root.nxpack` + `.nxidx`).
7. **codegen** — builds the host ReXGlue generator from the SDK, then translates your
   `default.xex` with the Title Update applied to C++.
8. **shaders** — builds SPIRV-Cross with the host compiler, takes devkitPro's `uam`, extracts the
   shader containers from `DATA_CORE.WAD` and `UPDATE_DATA_CORE.WAD`, adds the five shaders the
   game only makes at run time (four stored in the executable, one rebuilt from a stored one and
   checked by its hash), configures the host renderer, builds `renut_shader_cache_gen`, gives the
   alpha-tested pixel shaders their early alpha test (`tools/renut_early_alpha.py`, each copy
   self-checked against the original), translates to SPIR-V and GLSL and assembles the deko3d package.
9. **nro** — configures the Switch build with devkitA64 and builds the NRO with the name
   and icon from `settings.ini` (or `--name`, `--icon`); the author is always Nispero. The translated shaders are
   built into the NRO, as in the build tested on the console.
10. **assemble** — writes `output/switch/mtg14-nx/` (the NRO, the asset pack, `lua/` and `dlc/`)
    and its SHA256 manifest. The game writes its own `mtg14.toml` there at the first start.

Host tools use LLVM clang (18 or newer) with `-march=x86-64-v2` and the Visual Studio C++
libraries; CMake and Ninja must be native Windows builds (the MSYS2 ones fail with a signal-pipe
error and are skipped). If native Ninja stalls before running a command, set `MTG14_MAKE`
to the full path to native `mingw32-make.exe` before running `build.bat` to select the
MinGW Makefiles generator. LLVM and the Visual Studio libraries still build the host tools.
The Switch build uses Renut/deko3d.

For extracted inputs, use `--data` and `--tu` to point to the base and update folders.
`--dlc` points to a folder of original DLC packages. Use `--redo STEP` to repeat
a completed step or `--redo all` to rebuild all generated work.

## Publication checks

```bat
py -3 tools/check_clean.py
py -3 tools/check_includes.py
py -3 tools/make_release_zip.py --version v1.0.0
```

The ZIP tool runs both audits again and aborts if either fails. The source audit and ZIP select the files Git
would publish (`input/`, `output/`, `deps/` and the downloaded SDK libraries are ignored). The
ZIP goes to `../work/release/`, outside the public tree, and never contains a prebuilt NRO or
game assets. Keep the validation status current.
