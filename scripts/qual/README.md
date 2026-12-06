# Native qualification harness

`qualify.py` qualifies a deployed autocad-mcp build on the Windows host against AutoCAD LT. A passing run writes
`SUCCESS.json`, which feeds the runtime's `native-qualification.json` receipt. A failing run writes `FAILED.json`
naming its step and leaves the job as it was for inspection: no retry and no relaunch.

## Run folder

Copy `qualify.py` into an empty run folder, for example `C:/Temp/autocad-qual-<date>/run-01`. The folder holds:

- `J1/QUAL-J1.dwg`: a disposable copy of a multi-layout drawing with at least one A3 layout;
- empty `J2/` and `ipc-root/` folders.

## Running it

Run it with the runtime's own venv python. Only the AutoCAD LT processes the harness launches are touched.

| Environment variable | Meaning | Default |
|---|---|---|
| `AUTOCAD_MCP_RUNTIME` | The deployed runtime | `~/mcp-servers/autocad-mcp` |
| `AUTOCAD_QUAL_ACADLT` | The AutoCAD LT executable | `C:/Program Files/Autodesk/AutoCAD LT 2027/acadlt.exe` |
| `AUTOCAD_QUAL_OWNER_PIDS` | Comma-separated AutoCAD processes a person is using; the harness never targets them | none |

## What it covers

- **J1:** the multi-layout checks, including the A3 plots with `rendering_verified`.
- **J2:** a house-template drawing with:
  - the native checks in `tests/native/resources.lsp`: resources 18, plot resources 8, plot units 12;
  - a real ISO A3 mm layout plotted 1:1 through `system revision plot`, which must report `extents_check` "pass";
  - the command and geometry checks.
