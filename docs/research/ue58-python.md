# UE 5.8 Python Scripting — Command-Line Routes (Epic Docs Only)

**Sources**
- Scripting the Unreal Editor Using Python (UE 5.8): https://dev.epicgames.com/documentation/unreal-engine/scripting-the-unreal-editor-using-python?lang=en-US
- Command-Line Arguments in Unreal Engine (UE 5.8): https://dev.epicgames.com/documentation/unreal-engine/command-line-arguments-in-unreal-engine?lang=en-US
- Unreal Engine Command-Line Arguments Reference (UE 5.8): https://dev.epicgames.com/documentation/unreal-engine/unreal-engine-command-line-arguments-reference?lang=en-US

---

## Route 1 — Full Editor (`-ExecutePythonScript`)

**Exact command line** (from docs):
```cmd
UnrealEditor-Cmd.exe "C:\projects\MyProject.uproject" -ExecutePythonScript="c:\my_script.py"
```

**Required flags/arguments**:
- Project path (`.uproject`) as first positional argument
- `-ExecutePythonScript="<absolute_path_to_script.py>"` — quoted path to the Python file

**Behaviour**: Launches the **full Unreal Editor UI**, opens the project, loads the default startup level, then runs the script once everything is ready. Editor shuts down immediately after the script finishes.

**Prerequisites stated in docs**:
- Python Editor Script Plugin enabled for the project (Edit → Plugins → Scripting → Python Editor Script Plugin → Enabled → Restart)
- Editor Scripting Utilities plugin enabled (for simplified APIs)
- Project must be specified on the command line

---

## Route 2 — Commandlet / Headless (`-run=pythonscript -script=`)

**Exact command line** (from docs):
```cmd
UnrealEditor-Cmd.exe "C:\projects\MyProject.uproject" -run=pythonscript -script="c:\\my_script.py"
```

**Required flags/arguments**:
- Project path (`.uproject`) as first positional argument
- `-run=pythonscript` — selects the Python commandlet
- `-script="<script_file_or_code>"` — either an absolute path to a `.py` file (double-backslash escapes in the example) **or** inline Python code with `\n` for line breaks

**Behaviour**: Runs **without opening the Editor UI** (headless). The docs explicitly state: "This approach is very fast to execute, and can even run your scripts in headless mode without opening the Editor UI." Does **not** automatically load levels; script must call `unreal.get_editor_subsystem(unreal.LevelEditorSubsystem).load_level("/Game/maps/...")` as its first action.

**Prerequisites stated in docs**:
- Python Editor Script Plugin enabled for the project (same as Route 1)
- Project must be specified on the command line

---

## Which route works with NO editor window at all?

**Route 2 (Commandlet)**. The docs say verbatim: "can even run your scripts in headless mode without opening the Editor UI." Route 1 launches the full Editor UI.

---

## Prerequisites the docs state (both routes)

| Prerequisite | Where stated |
|---|---|
| Python Editor Script Plugin enabled per-project | Both routes; "You must have already enabled the Python Scripting Plugin in the Unreal Engine Project that you specify on the command line" |
| Editor Scripting Utilities plugin enabled | Route 1 only ("The approach above requires that you enable the Editor Scripting Utilities plugin") |
| Project (`.uproject`) passed as first positional arg | Both routes; all examples include it |
| Embedded Python 3.11.8 (UE 5.8) — no separate install needed | "The Python Editor Script Plugin contains an embedded version of Python 3.11.8" |
| `UE_PYTHON_DIR` env var + rebuild from source to change Python version | "To use a different version of Python, you can set the `UE_PYTHON_DIR` environment variable… then rebuild the Unreal Engine from source" |

---

## UNKNOWN — not stated in these Epic docs

- Whether `-ExecutePythonScript` works with `UnrealEditor.exe` vs `UnrealEditor-Cmd.exe` (all examples use `UnrealEditor-Cmd.exe`)
- Whether the commandlet route (`-run=pythonscript`) requires `UnrealEditor-Cmd.exe` specifically or also works with `UnrealEditor.exe`
- Maximum command-line length limits for inline `-script="code"` on Windows
- Whether relative script paths are resolved relative to CWD, project root, or `sys.path` (docs say "any path listed in `sys.path`" but don't define the default `sys.path` for the commandlet)
- Whether `-DisablePython` flag (listed in Command-Line Arguments Reference) disables both routes or only the commandlet
- Whether a cooked/shipping build can run either route (docs say "Python environment is only available in the Unreal Editor, not when your Project is running in the Unreal Engine in any mode")
- Exit codes returned by either route on success/failure
- Whether the commandlet route loads the full Editor subsystem (e.g., asset registry, level editor) or a minimal subset
- Required Windows SDK / Visual Studio version for the commandlet to run (not in these pages)