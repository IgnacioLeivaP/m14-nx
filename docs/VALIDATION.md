# Validation of the public source release

## v1.0.0 — complete installation from scratch (2026-12-06)

A clone of this repository, with the Xbox 360 packages copied unmodified into `input/` (base XBLA
package, Title Update #2 package and the four DLC packages), built with `build.bat` from a plain
`cmd.exe`. Every dependency was downloaded by `tools/fetch_thirdparty.py`; nothing came from the
development tree. The result was compared with the build that was tested on the console.

Toolchain: Windows 11, Visual Studio 2022 Build Tools (its CMake, Ninja and clang 19), devkitPro
(devkitA64, libnx, deko3d, uam), Python 3.9, Git for Windows.

| Check | Result |
|---|---|
| Packages found in `input/` by SHA-256; game and TU extracted | Passed: the extracted game is identical to the tested build's copy |
| Downloaded plume/uam/imgui/XenosRecomp + overlay, compared with the tree the port was built with | Identical (2751 files) |
| Downloaded SDK libraries (submodules pinned to rexglue-sdk v0.10.0) + this repository's FFmpeg files | Passed |
| Menu scripts | Passed: the seven Lua files match the tested build (two differ only in their first comment line) |
| Button icons and asset pack | Passed: 126 files; the original entries are kept and the two button-icon WADs, drawn by the public tool, differ from the development copy |
| Code generation from the user's XEX/TU | Passed: the 51,289 generated functions are identical to the tested build |
| Shaders: SPIRV-Cross build, extraction, translation, deko3d package | Passed: 1525 of 1525 shaders, including the five the game only makes at run time; `deko3d_glsl.bin` and `spirv_cache.zst` byte-identical to the tested build |
| Switch NRO compile and link, SD folder and SHA256 manifest | Passed (`READY`); same build options as the tested NRO |
| DLC packages copied to the SD folder | Passed: byte-identical |
| NRO metadata from `settings.ini` | Passed: name, author, version 0.1.0 and icon read back from the NRO |
| Changing name (with ñ/accents), author and icon, then running `build.bat` again | Passed: only the NRO is relinked (about one minute); UTF-8 name read back |
| The author is fixed (2026-12-06): `settings.ini` has no author line and an old `author = ...` line is ignored | Passed: `build.bat` relinked the NRO and every language entry of its NACP reads `Nispero` |
| Source audits (`tools/check_clean.py`, `tools/check_includes.py`) | Passed |

The NRO is not byte-identical to the tested one: this repository leaves out the development build's
diagnostic logging (off by default) and the build folder paths differ. The game code, shaders,
menu scripts and data are the ones listed above.

Problems found and fixed by this test (all present in the repository before it): missing FFmpeg fork
files and spdlog's `fmt` headers, undocumented `--thirdparty` sources (now downloaded, with the eight
files this port changes in `install/thirdparty_overlay/`), a shader-tool script that needed an MSYS2
clang64 that devkitPro does not install, the missing `tools/deko3d_host_shader.py`, the asset pack's
missing output folder, the SDK taking the port repository's Git tags as its own version, PC builds
without the Visual Studio environment, MSYS2 tools being picked from `PATH`, names with accents
garbled in the NRO, five shaders the game only makes at run time missing from the package, and the
early alpha test of six pixel shaders that the tested build had and the installer left out.

## Known gaps

- This NRO has not been played on hardware; the development build with the same shaders, menu
  scripts and DLC handling was.
- Built with Visual Studio's clang 19; the current official LLVM release was not tried.
