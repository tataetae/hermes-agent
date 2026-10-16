# Clara's ISPSoft handbook: lessons from the P14 offline PLC rebuild

Last consolidated: 2026-08-29, Asia/Bangkok  
Primary application observed: Delta ISPSoft 3.24 on Windows  
Primary target observed: Delta DVP-12SE and related SE-family offline projects  
Primary evidence: `ClaraRobotics/p14-plc` through commit `d78ead6`

This is the detailed working record behind the `ispsoft-offline-verification` skill. It combines what was learned from inspecting old site projects, creating and importing replacement programs, consolidating device comments, compiling in ISPSoft, closing and reopening native projects, exporting programs, decoding those exports, and comparing the result to the intended source.

It deliberately separates three kinds of statement:

- **Verified offline fact:** observed in the saved project, native compile result, export, decoded source, or repeatable static test.
- **Project convention:** a design choice used in P14; useful elsewhere only after review.
- **Field-only fact:** polarity, direction, timing, address transform, connectivity, or motion that an offline project cannot prove.

The most important conclusion is simple: **ISPSoft work is not complete when the ladder looks right or when the first compile is green. It is complete offline only when the saved native project survives reopen, the task assignments persist, the comments are present, and an exported source-level artifact matches the intended control contract.** Even then, field commissioning remains separate.

## Contents

1. Safety and claims
2. The evidence hierarchy
3. Plan the control contract before opening ISPSoft
4. Understand the project and package formats
5. Choose between preservation, clean rebuild, package import, and direct typing
6. Windows, Sandbox, VCL, focus, and modal-dialog behavior
7. Closed-loop vision and computer control
8. Project trees, POUs, cyclic tasks, and scan order
9. Ladder entry and editing mechanics
10. Network and device comments
11. Compile, save, reopen, export, decode, and compare
12. Removing stale architecture safely
13. PLC architecture and FSM lessons from P14 PLC3
14. Preserving working logic in P14 PLC1
15. PLC2 and DCIsoft lessons
16. What multimodal models were good and bad at
17. Failure patterns and recovery
18. Artifact and handoff standard
19. A practical end-to-end checklist
20. Verified P14 results and remaining limits

## 1. Safety and claims

### 1.1 Offline work is not controller work

Opening, editing, compiling, saving, and exporting an `.isp` project offline does not authorize any of the following:

- connecting to a controller;
- reading live controller memory when the request is offline-only;
- downloading a project;
- online editing;
- forcing `X`, `Y`, `M`, `D`, or other devices;
- jogging a servo or inverter;
- energizing a solenoid;
- running the machine; or
- bypassing a safety, commissioning, zone-clear, or work-present permit.

The P14 work stayed offline. The native projects were manipulated in Windows Sandbox or disposable copies, with the connection state offline and no defined live driver.

### 1.2 What a compile proves

A clean ISPSoft compile proves that ISPSoft accepted the project for the selected PLC family and that it found no compile-time errors or warnings. The objective-code step count is also a useful persistence fingerprint.

It does **not** prove:

- that an input is wired to the documented terminal;
- that a sensor is normally open or normally closed;
- that a solenoid's logical command produces the intended mechanical direction;
- that a DVP timer uses the assumed time base in the actual deployment;
- that a cylinder moves within the selected timeout;
- that a servo position-reached output is wired, fresh, and correctly identified;
- that raw Modbus holding-register addressing uses the assumed zero/one-based transform;
- that the configured slave/unit ID is correct;
- that DCIsoft clears a destination register on link failure;
- that a robot is clear of the mechanism;
- that two moving mechanisms have collision clearance; or
- that a sequence is safe to run on site.

Use precise language: `compiled and persistence-checked offline` is accurate. `tested`, `working`, `safe`, or `commissioned` is inaccurate unless the required physical evidence exists.

### 1.3 Fail closed when a fact is missing

The P14 PLC3 build intentionally left commissioning permits and unproved direction channels false or impossible. That is a feature, not unfinished cleanup. Missing evidence must prevent motion instead of being replaced with a convenient constant, first-scan set, spare communication bit, or generic `servo on` status.

In particular, a communication word that was true on the previous scan can become dangerously stale. First-scan clearing is not a disconnect watchdog. If the transport retains the last value after the cable or service fails, a freshness heartbeat and bounded watchdog are required before a safety-related permit can depend on it.

## 2. The evidence hierarchy

Different artifacts answer different questions. Do not make one artifact carry more authority than it has.

| Evidence | What it is good for | What it cannot prove alone |
| --- | --- | --- |
| Owner/site statement | Naming, intended behavior, known-good baseline, mechanical facts | Exact ladder implementation unless corroborated |
| Known-good site `.isp` | Proven legacy behavior and native project structure | Current comments, newly added devices, undocumented field wiring |
| ISPSoft `.rcm` export | Device-address comments and historical on-site naming | Whether a device is used, written, or safe |
| ISPSoft program export / decoded native source | Exact POU bodies, networks, instructions, comments, task metadata | Live electrical behavior |
| Backend/frontend code and contract docs | External writer/reader expectations and UI behavior | PLC-side address existence or ownership |
| Electrical I/O spreadsheet | Cable and terminal intent | Actual PLC device address or current ladder ownership |
| Static audit | Collisions, writer counts, forbidden devices, comment coverage | Scan-time behavior or field behavior |
| Offline IL simulation | Selected scan/state invariants | Native ISPSoft acceptance or real hardware behavior |
| First ISPSoft compile | Native syntax/type acceptance | Save persistence, task survival, correct export |
| Reopen compile | Saved-project persistence | Field commissioning |
| Native export comparison | Saved executable content and POU inventory | Physical response |
| Read-only live audit | Actual identity/address/value observations | Authorization to write or move |
| Guarded commissioning | Polarity, direction, timing, motion, disconnect behavior | Broad collision certification unless explicitly tested |

For P14, the authoritative answer usually required a three-way cross-check:

1. ISPSoft device comments and native program export;
2. backend/robot/frontend contract and implementation; and
3. current owner correction or known-good site behavior.

If those sources conflict, document the conflict and stop the affected implementation. Do not synthesize a fourth convention.

## 3. Plan the control contract before opening ISPSoft

GUI work becomes much safer when the intended result already exists as a reviewable text contract.

### 3.1 Inventory the repository first

Before launching ISPSoft:

- inspect every relevant branch, especially development/revision branches;
- pull/fetch if permitted and confirm the exact commit under review;
- list `.isp`, `.bak`, `.MPU`, `.src`, `.txt`, `.rcm`, `.ini`, spreadsheets, screenshots, and handoff notes;
- read prior audits and commissioning checklists;
- find old exports before spending time re-exporting a project;
- locate the current backend/frontend variable maps; and
- separate active deliverables from `__old`, archive, scratch, and superseded candidates.

P14 contained several plausible-looking but stale architectures. Reading one README or one Python enum was not enough.

### 3.2 Build an ownership table

For every device in scope, record:

- address and type;
- semantic name;
- physical or application meaning;
- writer POU/network;
- reader POU/network;
- reset owner;
- normal value and fault value;
- whether it is edge-triggered, level-triggered, latched, or derived;
- communication direction, if any;
- whether its polarity/direction is verified; and
- whether it is field-only, reserved, or uncommissioned.

The questions that caught real defects were not only `where is this used?`, but also:

- Who is the **only** writer?
- Can a stale acknowledgement satisfy a new request?
- Does a comment call this a command even though the ladder treats it as status?
- Does the reset happen in the same ownership domain?
- Can Line A write a Line B device?
- Is the final `Y` written in one place or scattered across FSMs?

### 3.3 Write the state table before the rungs

For each FSM state, write:

- state number and legacy meaning;
- entry condition;
- outputs held for the entire state;
- completion evidence;
- timeout/fault evidence;
- next state;
- abort behavior; and
- how the sequence returns to idle.

This prevented a common AI failure: generating plausible rungs that do not form a coherent scan-to-scan machine.

### 3.4 Decide physical-output ownership

The successful PLC3 architecture used four application POUs that operate on internal `M/D/T` devices and one final `XY_LINK` POU that owns physical I/O. This made the following checks possible:

- only one POU references physical outputs;
- every semantic request reaches exactly one physical output writer;
- no physical output is latched with `SET/RST` accidentally;
- uncertain channels can terminate in explicit impossible/fail-closed rungs; and
- FSM behavior can be simulated without pretending physical I/O is available.

This is a project convention, not a universal rule. It is especially valuable when the user explicitly wants all logic in `M/D` and final mapping in an X/Y linking POU.

## 4. Understand the project and package formats

### 4.1 `.isp` and `.bak`

An ISPSoft `.isp` is a native project container. A sibling `.bak` may be a useful recovery artifact, but it must not be assumed current. Hash both and record which one was actually opened.

Older notes said that all `.isp` files are opaque/encrypted and readable only through the GUI. That statement is too broad. The more accurate lesson is:

- protected/password-locked sources must not be bypassed;
- unprotected projects can sometimes be decoded with a compatible ISPSoft codec;
- an offline decoder is an inspection/build aid, not a replacement for ISPSoft's native compile; and
- ISPSoft may have the file open with lock/overlay state, so close it before any container-level work.

The codec examined during P14 work preserves/validates container headers, raw DEFLATE payloads, CRC-32, source encoding, and line endings for supported unprotected containers. Treat this as tool-specific capability and verify every round trip.

### 4.2 `.MPU` all-program exports

The all-program package was the most useful transfer and audit format in the P14 work. It allowed a clean project to receive a reviewed set of POUs, and it provided a host-visible artifact that could be decoded and compared afterward.

Important distinctions:

- An `.MPU` can contain program source, network comments, symbol metadata, and program inventory.
- An exported `.MPU` does not prove the programs were assigned to a cyclic task.
- An exported `.MPU` does not prove device comments were imported into the native project.
- Package metadata and protection flags can make extraction tool-specific.
- The P14 verifier compared native executable network blocks instead of assuming raw archive equality.

### 4.3 Program-text imports and decoded `.src`

Text representations are excellent for review, version control, search, writer-count audits, and simulation. They are not all entered the same way.

The critical syntax distinction learned was:

- native/export/import source commonly contains constants such as `K0`, `K20`, or `K255`;
- direct typing into the ladder editor sometimes requires plain decimal operands such as `MOV 0 D5020` or `TMR T4 20`; and
- ISPSoft may normalize that entry back to `K0` or `K20` in its export.

Do not apply the `no K prefix while typing` rule to generated/native package source. Do not apply exported `K` syntax blindly to the interactive instruction editor. Verify the exact input route in a disposable project.

### 4.4 `.rcm` device comments

The observed `.rcm` format used an ISPSoft header followed by records shaped like:

```text
[Version]=ISPSoft_Version_1
[Title]=
[Company]=
[Designer]=
X0::semantic comment
M100::semantic comment
D7000::semantic comment
```

CRLF line endings were mandatory in the observed ISPSoft 3.24 imports. LF-only files could be silently ignored with no useful error. Normalize deliberately, retain a source copy, and verify by re-export or native inspection.

ISPSoft can sort records differently during export, clear header metadata, or emit an empty row. Compare semantic device/comment pairs, not line position alone.

## 5. Choose between preservation, clean rebuild, package import, and direct typing

There are four distinct workflows. Choosing the wrong one wastes time or changes behavior unnecessarily.

### 5.1 Preserve a known-good site project

Use this when the existing machine function is proven and the requested change is cleanup, comments, linking, or a narrow addition.

P14 PLC1 was the clearest example. An earlier clean-room rewrite looked orderly but displaced site-proven conveyor behavior. The correct response was to start again from the actual 2022 project that ran the conveyors on site, preserve its POU bodies and human comments, remove only verified obsolete pallet-stack/transport material, add Laobao and X/Y readability around it, and prove the body match after export.

Rule: **working legacy logic is a behavioral specification even when it is not stylistically ideal.** Improve readability without silently redesigning it.

### 5.2 Build a clean replacement project

Use this when the old project is blank, incomplete, test-only, based on the wrong CPU family, or contains interwoven stale architecture that cannot be safely pruned.

The P14 PLC3 replacement started as a clean DVP-SE project and imported exactly five reviewed POUs. This made stale-POU absence provable. The final tree was not inferred from a successful import dialog; it was checked by name, compiled, saved, reopened, and exported.

### 5.3 Import a complete reviewed package

This was the efficient path for large changes. Hundreds of networks were prepared and audited as text/package source, then imported in one controlled GUI operation. Direct entry of that volume would have multiplied focus, dialog, coordinate, and transcription risks.

The package workflow still requires:

- exact POU inventory check;
- explicit cyclic task assignment;
- current device-comment import;
- native compile;
- persistence check; and
- exported source comparison.

### 5.4 Type a bounded change directly

Use direct typing for a small correction when package regeneration would be disproportionate and the edit can be verified immediately. Good examples are changing one operand, adding a simple reset/pack/decode network, or correcting a register comparison.

Keep the blast radius small. After structural changes, re-observe the ladder before the next click. Export and diff the affected POU; screenshots alone are not enough.

## 6. Windows, Sandbox, VCL, focus, and modal-dialog behavior

ISPSoft 3.24 is a legacy VCL/MDI application. Many apparent automation failures were actually window-state or focus failures.

### 6.1 Why Windows Sandbox helped

Sandbox gave a clean, disposable environment for:

- creating a new offline project with the correct PLC family;
- importing a package without contaminating the host project;
- deleting stale POUs only in a recoverable copy;
- checking first compile and reopen compile; and
- exporting final artifacts into a mapped host folder.

Sandbox did not remove the need for verification. Direct text injection could fail even when mouse control worked. Exports could land in guest-only `ProgramData`. The robust transfer method used native Browse/Save dialogs and mapped directories, followed by host-side timestamp, size, hash, and decode checks.

### 6.2 Multi-display and restored-window traps

ISPSoft remembers MDI child placement. A ladder editor can reopen on a second display while the capture process sees only the first. A POU can reopen behind a full-size Local Symbols view. Crash recovery can restore two cascaded editors and make both unreadable.

Reliable recovery:

1. inspect the Window menu to see what is truly open;
2. close all forms/editors;
3. stabilize the project tree;
4. open one target POU;
5. maximize the child editor; and
6. verify the title/POU through both the tree selection and Window menu.

Do not keep double-clicking stale coordinates. The tree can auto-scroll, and a wrong double-click can open or select a different POU.

### 6.3 Modal and ghost dialogs

When clicks make no visible change, check whether the main window is disabled and enumerate top-level/dialog windows. Causes observed across ISPSoft sessions included:

- compile/export warnings;
- an unresolved Jump-to dialog;
- Add Symbol dialogs;
- blank Delta ISPSoft modal windows;
- the compile-message child panel intercepting input;
- floating ladder instruction editors retaining focus;
- file-overwrite confirmation dialogs; and
- unrelated crash dialogs from another process overlapping the target.

The correct reaction is not to repeat the click. Read the dialog, dismiss it intentionally, confirm the main window is enabled, then re-observe the target.

### 6.4 Focus is part of state

After using a menu or compile panel, keyboard focus can remain in the tree or another child. Before typing an instruction, establish focus on the intended ladder cell and verify the active-cell visual state. If text never appears, check focus and any floating editor before suspecting the mnemonic.

### 6.5 Coordinates are observations, not constants

Coordinates recorded at 1920×1080 were useful diagnostic examples, but they are not durable automation APIs. DPI, display, panel sizes, zoom, comment visibility, network height, scroll position, and modal windows change the target.

Prefer, in order:

1. a stable keyboard shortcut or menu mnemonic;
2. native dialog control discovery;
3. project-tree type-ahead plus selected-row verification;
4. detected text/control bounding boxes; and
5. a pixel coordinate derived from the current screenshot.

Never use a coordinate from a previous structural state.

## 7. Closed-loop vision and computer control

### 7.1 The operating loop

The reliable GUI loop was:

1. capture the full desktop;
2. identify the current application, active project, open dialogs, target POU, scroll position, and active control;
3. choose one action;
4. execute it;
5. capture again;
6. compare expected and actual state; and
7. stop and diagnose if the state did not change as expected.

This is slower than open-loop clicking but much faster than recovering from a corrupted neighboring network.

### 7.2 Use deterministic evidence before semantic vision

Useful deterministic signals included:

- Win32 window enumeration and enabled/disabled state;
- native dialog child controls and button text;
- selected-row background color;
- active network/cell highlight;
- scrollbar thumb position;
- before/after pixel-difference clusters;
- file size, timestamp, and SHA-256; and
- exported source and network counts.

OCR and vision helped answer `what window is this?` and `where is the target?`, but they were not authoritative for dense ladder operands. Small text, overlapping comments, comparison blocks, and folded networks caused misreads.

### 7.3 Screenshots are navigation evidence, not source truth

Screenshots are valuable for proving:

- the POU/task tree after reopen;
- the compile result pane;
- the comment view;
- the export-success dialog; and
- the absence/presence of a blocking modal.

They are weak evidence for exact ladder source. The exported native package and decoded network blocks are better for register numbers, instruction order, and writer counts.

## 8. Project trees, POUs, cyclic tasks, and scan order

### 8.1 Programs and scheduled programs are different

A POU can exist under `Programs` and still never execute. The actual cyclic order is under `Tasks > Cyclic Task`. ISPSoft error 1000, `The cyclic task need to assign at least one POU`, means the code exists but is not scheduled.

The completion proof must record both:

- exact POU inventory; and
- exact cyclic task order after reopen.

### 8.2 Scan order is a design dependency

P14 PLC3 used this order:

1. `LIMIT_SERVO_LINK`
2. `CSLAP_A_FSM`
3. `CSLAP_B_FSM`
4. `MAGAZINE_FSM`
5. `XY_LINK`

This ordering establishes a deliberate flow from physical/protocol input decoding, through application state, to the sole physical output writer. Changing it can change one-scan behavior. Treat it as executable design, not cosmetic ordering.

### 8.3 Add before delete

When replacing architecture:

1. create/import the replacement POUs;
2. assign and inspect them;
3. prove replacement coverage;
4. identify stale POUs by exact name and function;
5. remove only those verified targets; and
6. inspect the final tree again.

A dialog closing does not prove deletion or import. The tree and later export do.

### 8.4 Stale POU means functionally superseded, not merely old

Do not delete a POU because its name looks old or because it is missing from a backend enum. Determine whether it:

- has an active task assignment;
- contains live physical writers;
- maintains an application register contract;
- owns a serial/RS-485 device;
- is wholly inactive;
- is test-only; or
- is covered by a reviewed replacement.

P14 cleanup retained the unrelated RS-485 distance-sensor monitor while removing an obsolete Ethernet/UDP monitor. Transport cleanup must be precise.

## 9. Ladder entry and editing mechanics

### 9.1 Typed entry is an editor protocol

The ladder editor is not a normal text editor. It interprets mnemonics, operands, tabs, active cells, and Enter sequences. The exact interaction matters.

Observed useful patterns included:

- click/select one valid ladder cell;
- type one instruction and commit it;
- allow ISPSoft to advance to the next cell for a short series chain;
- use slower typing and a pause before/after Enter;
- inspect for dialogs after each instruction; and
- compile/export after a bounded group.

Some multi-operand instructions behaved better when the mnemonic and operands were entered field-by-field with Tab. Some comparison forms that failed as `AND=` entry succeeded when entered as an `LD=` rung starter and were normalized by ISPSoft afterward.

These are observations from a specific ISPSoft version and project family. Prove unfamiliar instructions in a disposable ladder before using them in a real candidate.

### 9.2 Source syntax and typed syntax differ

This deserves repetition because it caused confusion:

- imported/native source: `MOV K0 D7400`, `TMR T4 K20`, `LD= D7520 K255`;
- interactive typing may require: `MOV 0 D7400`, `TMR T4 20`, `LD= D7520 255`;
- exported source can normalize back to `K` constants.

Therefore, a text package that is correct for import may be wrong if pasted as keystrokes, and a typed instruction transcript may look different after export without changing execution.

### 9.3 Do not rely on the clipboard for ladder networks

In observed ISPSoft ladder copy operations, the Windows clipboard held only a small registered-format token, while the actual ladder data traveled through ISPSoft's internal/shared mechanism. It was possible to paste between ISPSoft instances, but not to synthesize a ladder network by writing plain text to the clipboard.

Implication: use a native program/package import for bulk transfer. Do not plan an `edit exported text → place it on clipboard → paste as ladder` workflow.

### 9.4 Editing existing operands

For small operand changes, the safer pattern was field-oriented:

1. single-click the operand/instruction cell;
2. verify the active/yellow editor state;
3. clear only the intended field;
4. type the replacement;
5. use Tab to move through operands when appropriate;
6. verify the next active field; and
7. press Enter to commit.

Double-clicking an operand could open Add Symbol rather than edit the value. Undo could remove more than intended, including an entire network. After any undo batch, export/diff instead of assuming only the last character changed.

### 9.5 Structural edits invalidate coordinates

Adding, deleting, inactivating, folding, unfolding, or commenting a network changes vertical layout and sometimes numbering. Before the next action:

- re-read network headers;
- verify the selected left-rail marker or active band;
- verify the status bar or insert target; and
- ensure the click will not land in a neighboring network.

### 9.6 Separate networks can be clearer than graphical branching

During direct typed entry, branch-control mnemonics and parallel placement were fragile. For the P14 FSMs, one transition per network also improved auditability. Each network could state one guard, required evidence, actions, and next state.

This is not a claim that ISPSoft cannot represent branches. It is a robust authoring pattern for reviewable state machines and low-risk automated entry.

## 10. Network and device comments

### 10.1 Two comment systems

ISPSoft has two distinct documentation layers:

- **network comments** explain why a rung/network exists and what proof it requires;
- **device comments** explain what an address means and who/what owns it.

They have separate display toggles and separate persistence/export behavior. Inline device comments can make ladder networks much taller and can be mistaken by OCR for network comments.

### 10.2 What a good network comment contains

A useful network comment answers:

- purpose;
- state or phase;
- transition evidence;
- outputs held or cleared;
- timeout/fault behavior; and
- devices reviewed by the network.

For example, `Wait up to 2.0 s for popup UP feedback; fault if proof is missing` is better than `Timer 0`.

### 10.3 What a good device comment contains

Use concise operational naming. A strong comment typically includes:

- location or mechanism;
- function;
- direction or state;
- source/destination for communication words;
- active-low/active-high only when proved; and
- `UNVERIFIED`, `RESERVED`, `FREE`, or `FAIL-CLOSED` when appropriate.

The preferred inverter style was semantic and searchable, such as `M2F - Inverter 2 forward, input conveyor`, while preserving the engineers' established names where they carried site meaning.

Do not erase a human comment merely because its English is imperfect. Correct stale meaning, consolidate duplicates, and retain evidence-bearing direction notes.

### 10.4 Coverage is measurable

The P14 completion target was every referenced `X/Y/M/D/T` device having a nonblank, current comment, plus every executable network having an embedded comment. Coverage scripts counted the native used-device set and matched it against the RCM.

This is stronger than visually checking several pages, but representative GUI inspection is still useful because it proves the comments were imported into the saved project, not merely present in a sidecar file.

### 10.5 The Used Device view is filtered

The Used Device Comment view shows devices the ladder actually uses. A blank or incomplete project can therefore show an empty grid even after a successful RCM import. The View/Edit page may start at a different address family or below the target range.

Verification should combine:

- expected `.isp` size/metadata change after save;
- representative GUI spot checks;
- device-comment export/re-import when practical; and
- semantic comparison of exported address/comment pairs.

### 10.6 Naming and language

Use the user's terminology and American English. For P14:

- `Center Slap`, not `Centre Slap`;
- preserve `CONVEYER_A`/`CONVEYER_B` if those are the actual POU names, even though `conveyor` is the standard spelling;
- do not silently rename a POU in a way that breaks task or documentation references; and
- record corrected terminology in comments/docs without pretending the native identifier changed.

## 11. Compile, save, reopen, export, decode, and compare

### 11.1 First compile

Compile only after every intended program is assigned to the cyclic task. Record:

- PLC family/project;
- error count;
- warning count;
- objective-code steps; and
- any normalized warnings or dialogs.

Do not rely on an old compile panel. Capture the result of the current run.

### 11.2 Save after compiling

Compiling can mark the project modified even if no rung was edited afterward. Save the compiled state explicitly before closing.

### 11.3 Close and reopen the same path

Reopening is the persistence test. ISPSoft's recent-project behavior and MRU state can open a similarly named old project, so verify the full path/title. Then check:

- exact POU tree;
- exact cyclic task order;
- comments;
- compile result and step count; and
- absence of stale/test POUs.

### 11.4 Export from the reopened project

Exporting the reopened project proves that the persisted native state, not only the in-memory edit, contains the intended programs. Use the all-program export with the exact intended POU selection.

Check the destination directory afterward. ISPSoft filename fields can truncate without a conspicuous error, and Sandbox exports can land in unexpected guest locations.

### 11.5 Decode and compare at native network boundaries

The most useful source-level comparison was POU-by-POU and network-block-by-network-block. ISPSoft can normalize:

- line endings;
- blank lines;
- empty `VAR_EXTERN` containers;
- source ordering;
- device-comment ordering;
- project header metadata; and
- unused local-symbol backing addresses.

Those changes can alter the whole-source hash without changing any executable network. Therefore:

- retain hashes for identity and audit;
- compare POU names and task metadata;
- compare executable native network blocks;
- compare critical instruction sequences; and
- explicitly document accepted metadata-only differences.

Do not normalize away executable differences.

### 11.6 Export network boundaries are authoritative

Instruction-list parsers can split or combine lines differently from ISPSoft. For comment counts and executable equivalence, use ISPSoft's native exported network boundaries when available.

## 12. Removing stale architecture safely

### 12.1 Separate transport from application data

P14's old architecture used PLC-side Ethernet/UDP/socket logic. The new direction used Modbus TCP/DCIsoft and direct keyed pymodbus routes. The correct cleanup did not simply delete every old-looking D register.

It preserved application contracts such as:

- PLC2 packed safety/status word `D2169` consumed by PLC1;
- the documented but unimplemented/reserved opposite word `D2269`;
- robot alarm/emergency/servo-on status mirrors `D3001...D3003`; and
- established `D5000...` and `D7100...` application windows.

It removed only verified obsolete socket POUs/devices and the Ethernet-specific monitor table, while retaining the unrelated RS-485 distance-sensor monitor.

### 12.2 Human direction comments matter

Old engineers' comments can be the only surviving evidence that a word is PLC1-to-PLC2 rather than PLC2-to-PLC1. Preserve and reconcile those comments before replacing a transport. Do not infer direction from similar numbers or a backend enum.

### 12.3 Reservations are not implementations

If an old document says a word is reserved but there is no verified writer or reader, keep it labeled as a reservation. Do not add a network merely to make the diagram look symmetric.

### 12.4 Stale physical I/O can become free only after proof

P14 PLC1 had many old pallet-stack inputs associated with unreliable robot pallet picking. Those addresses could be documented as free only after confirming the stale POUs were removed and the retained ladder no longer referenced them. `not in the new design` is not enough; check native source usage.

## 13. PLC architecture and FSM lessons from P14 PLC3

This section records project-specific design lessons. Reuse the reasoning, not the addresses, on another machine.

### 13.1 Five-POU separation

The final PLC3 structure was:

1. `LIMIT_SERVO_LINK` — input/servo/communications decoding and internal proofs;
2. `CSLAP_A_FSM` — Center Slap A sequence;
3. `CSLAP_B_FSM` — Center Slap B sequence;
4. `MAGAZINE_FSM` — shared pallet magazine, popups, lift, clamp, and faults; and
5. `XY_LINK` — the sole final physical X/Y link/output writer.

This gave clear ownership and made static checks meaningful.

### 13.2 Legacy state numbering was worth preserving

The user requested the old Center Slap FSM state numbers because the robot/backend and site operators already understood them. The final FSM used legacy normal states `0,1,2,3,4,5,6,10` plus fault `99`.

Preserving state meaning reduced integration risk. Improving comments and proof conditions was safer than inventing a new state vocabulary.

### 13.3 Timers and position-reached signals serve different purposes

Two mistakes were corrected:

1. A servo move must not be declared complete merely because a timer elapsed. Completion must use the correct position-reached feedback.
2. A physical cylinder needs a bounded feedback timeout. Waiting forever for a popup limit switch is not acceptable.

The resulting pattern was:

- Center Slap servo motion completes on fresh composite position-reached evidence;
- elapsed-time logic is used to fault a missing feedback, not fabricate completion;
- popup cylinders use real `K20` watchdogs, interpreted as 2.0 seconds only under the reviewed DVP-12SE 100 ms base; and
- the lift-to-clamp transition uses a deliberate 2.0-second settling delay **after lift-at-center proof**, while continuing to require center proof.

The settling timer is process stabilization, not motion completion. It accounts for imperfect box-edge placement before clamping.

### 13.4 Fresh feedback, not stale feedback

A position-reached bit may already be high from the previous move. If a new command accepts that level immediately, it can skip the move.

The Center Slap FSM therefore required a fresh low-to-high composite XY PR sequence for each commanded move. This was checked independently for P51 and P52.

### 13.5 Double stack requires two slap moves

The user's correction was decisive: a double-stack cycle has two separate slap actions, one at servo position 51 and one at position 52. Physical COMPLETE cannot be published after P51.

The final design:

- commands and verifies P51 in the first part of the cycle;
- retains the hold for one scan before the P52 falling-edge command;
- commands P52 as a second independent move;
- requires a separate fresh PR low-to-high sequence for P52; and
- publishes physical COMPLETE only after P52 finishes.

Lower/raise vertical transactions for stations 11/15 remain independent of those two slap state numbers. Reusing legacy states 5/6 for an unrelated vertical operation would have broken the established sequence meaning.

### 13.6 A and B must remain independent

The static audit checked that A's FSM did not use B-owned state/proof/request devices and vice versa. Shared physical resources belong in an explicit arbitration FSM, not hidden cross-line contacts.

### 13.7 No local robot-sync X100+ assumption

The actual PLC3 did not have proved local `X100+`/`Y100+` robot-sync I/O. Those invented rungs were removed. Robot-clear evidence was assigned to a word-based PLC2-to-PLC3 DCIsoft contract, with independent A/B proofs and fail-closed placeholders until the source writers are approved.

### 13.8 Sole physical output writer

The final audit proved:

- only `XY_LINK` referenced physical outputs;
- each of 44 local PLC3 outputs had exactly one `OUT` writer;
- no physical output used latching `SET/RST`; and
- unproved up/down and magazine-switch channels ended in impossible/fail-closed rungs.

This prevents two POUs from fighting over the same output and makes field direction approval localized.

### 13.9 Comments are part of the safety case

All 278 native PLC3 networks and all 280 referenced devices were covered after the DCIsoft update. Comments named the purpose and proof of each network, not merely its state number. That made it possible to review the timeout-versus-completion distinction and trace every semantic request to a final physical writer.

## 14. Preserving working logic in P14 PLC1

### 14.1 The clean rewrite was the wrong baseline

The user identified the actual working 2022 project after an earlier candidate had been reconstructed from incomplete assumptions. The correct solution deleted the prior PLC1 candidate and rebased on the site-proven conveyor logic.

The lesson is broader than P14: when machinery works on site, preserve the exact functional ladder unless the user asks for a behavioral change. A prettier state machine is not automatically an improvement.

### 14.2 Improve readability around the proven body

The PLC1 rebase preserved:

- original POU names;
- original network order and function;
- human-written comments with operational meaning;
- conveyor A/B behavior;
- slip-sheet behavior; and
- safety behavior.

It improved:

- consolidated device comments;
- semantic inverter naming;
- explicit free/stale input labels;
- Laobao data acquisition/capture; and
- a final `X_Y_LINKING` boundary where appropriate.

The post-reopen export compared every POU body against the generated known-good candidate. Only empty external-variable containers were normalized.

### 14.3 Laobao raw words: do not combine bytes without a requirement

The P15 handover was the reference for Laobao acquisition. The final P14 PLC1 candidate retained raw full-word measurements rather than inventing byte-combination logic. It used the sensor/capture structure from the proven reference and kept channel identity explicit.

The final verified seven-POU project used `LAOBAO` and `X_Y_LINKING`, compiled at `0/0/816`, and included an `X77` Laobao trigger label. Any actual robot OT421/OT422 capture chain and field identity remained a separate commissioning task.

### 14.4 Comments for old VACON drives and new inverters are separate documentation problems

The backend spreadsheet covered newly added inverter groups, while PLC1/PLC2 retained older VACON numbering. A single flat list was misleading. The repo therefore documented legacy and new groups separately, with controller ownership and semantic names.

## 15. PLC2 and DCIsoft lessons

### 15.1 Word exchange is the reviewed boundary

For the P14 DVP-SE exchange, Boolean proofs were packed into words in ladder and forwarded as D-register blocks. The reviewed table used three PLC3-master sets:

1. receive PLC2 `D2169` into PLC3 `D7520`, quantity 1;
2. receive PLC2 `D2600...D2607` into PLC3 `D7521...D7528`, quantity 8; and
3. transmit PLC3 `D7530...D7537` into PLC2 `D2610...D2617`, quantity 8.

Guard gaps `PLC2 D2608...D2609` and `PLC3 D7529` were deliberately left unassigned. Spares were reserved but had no actuating meaning.

### 15.2 Do not guess raw Modbus transforms

ISPSoft symbolic devices and DCIsoft table entries do not by themselves prove the backend's raw holding-register number. Record the function, unit/slave ID, symbolic device, and any zero/one-based offset displayed by the actual configuration. Use read-only FC03 evidence before enabling direct writes.

### 15.3 First-scan reset is not freshness

PLC3 clears `D7520` and `D7521` on first scan. That prevents startup garbage but does not prove disconnect clearing. Before enabling `M81`, prove fail-zero behavior or add a PLC-side heartbeat/watchdog that expires stale data.

### 15.4 Start commissioning with harmless data

The first link test should use a reserved, non-actuating word/bit and observable readback. Do not use a physical output, FSM request, commissioning permit, or safety proof as a connectivity test.

Prove:

- source/destination direction;
- word order;
- update interval;
- timeout and retry behavior;
- cable/service interruption behavior;
- reconnect behavior; and
- one-writer ownership at both endpoints.

## 16. What multimodal models were good and bad at

The user was explicitly evaluating whether a small vision model could drive ISPSoft. The honest answer from this work is: **vision helps navigation, but model size and closed-loop discipline matter; source-level proof matters more.**

### 16.1 Where a small vision model can help

A small multimodal model can be useful as a tightly scoped operator when it receives:

- the exact project path and expected title;
- a prevalidated package and `.rcm`;
- one current screenshot at a time;
- one action at a time;
- a precise expected visual state;
- an instruction to read every dialog;
- a hard stop on uncertainty; and
- a nonvisual export/hash checker afterward.

Suitable tasks include finding a menu, identifying a native file dialog, confirming that a compile result is visible, or selecting a clearly named POU.

### 16.2 Where it was too small

Muse/Glimmer did not finish the full P14 PLC3 workflow reliably. The retry card was later archived as superseded after the project was completed with the stronger closed-loop workflow. The weak points were not only raw visual recognition; they were maintaining the whole control contract, distinguishing stale from current architecture, tracking focus/modal state, and verifying persistence/export across a long session.

Do not ask a small model to invent or validate:

- the complete machine flow;
- address ownership;
- safety interlocks;
- a multi-POU FSM;
- timer-versus-feedback semantics;
- stale POU deletion scope;
- communication-loss behavior; or
- final field readiness.

Those require stronger reasoning and nonvisual evidence.

### 16.3 A strict prompt is necessary but not sufficient

`Open ISPSoft, fill these ladders, compile, and verify` is still too broad. A useful operator prompt should specify:

1. offline-only boundary;
2. exact input project/package/comment files and hashes;
3. exact final POU names and cyclic order;
4. one-action capture/verify loop;
5. modal-dialog check before every retry;
6. exact compile expectations;
7. save/close/reopen requirement;
8. all-program export destination;
9. no success claim until host-side decode/comparison passes; and
10. stop conditions for project mismatch, unexpected POU, compile difference, or uncertain dialog.

The prompt reduces wandering; it does not replace an independent verifier.

### 16.4 Vision should drive the GUI, not certify the ladder

The best division of labor was:

- deterministic scripts and a stronger reasoning model design/audit the text contract;
- GUI vision locates and verifies controls;
- ISPSoft compiles and persists the native project;
- export/codec tooling compares exact source;
- a human commissions physical behavior.

## 17. Failure patterns and recovery

### 17.1 `Nothing happened`

Check, in order:

1. is the expected ISPSoft instance foreground/current?
2. is the project title/path correct?
3. is the main window disabled by a modal?
4. is a floating/ghost dialog present?
5. is focus in the project tree, compile panel, Local Symbols, or file dialog?
6. is the target on another display?
7. did the layout or scroll position change?
8. did the action produce a subtle selection change rather than open an editor?

Do not blindly replay the same input.

### 17.2 Import appears to succeed but nothing is visible

Possible causes:

- wrong project/MRU instance;
- LF-only `.rcm` ignored;
- viewing Used Device Comments in a blank project;
- comments at a different device page/range;
- imported programs not assigned to the cyclic task;
- an incomplete program selection; or
- import landed in an in-memory project that was never saved.

Use the tree, task list, native file size/hash, re-export, and reopen compile to distinguish them.

### 17.3 Compile is green but behavior is wrong

Look for semantic problems that a compiler cannot catch:

- duplicated physical writer;
- stale PR/ack accepted as fresh;
- timer used as motion completion;
- output not held through a waiting state;
- A/B ownership crossed;
- state number reused for a different legacy meaning;
- unassigned POU;
- wrong scan order;
- stale communication bit retained after disconnect; and
- direct X/Y logic bypassing the intended linking POU.

### 17.4 Export differs from generated source

Classify differences before reacting:

- line ending only;
- comment or device ordering only;
- empty metadata container;
- unused local symbol backing address;
- POU order/task order;
- network boundary/comment;
- instruction or operand; or
- missing/extra POU.

Only the first four may be benign after review. The latter categories require correction.

### 17.5 Recovery should be reversible

Prefer:

- save a messy artifact separately for diagnosis;
- close ISPSoft cleanly;
- restore a known-good native copy;
- reopen and compile the baseline;
- reapply one bounded change; and
- export/diff again.

Avoid repeated undo across structural edits. Never delete stale auto-backups or user files casually; preserve recovery evidence unless cleanup is explicitly requested and exact targets are verified.

## 18. Artifact and handoff standard

A recoverable handoff should include:

- native `.isp` and relevant `.bak`;
- all-program `.MPU` export from the reopened project;
- decoded `.src` or extracted representation when supported;
- individual program-text imports or generated source authority;
- current `.rcm` device comments;
- network-comment/ownership documentation;
- static audit output;
- offline simulation output, if any;
- compile and reopen-compile screenshots;
- post-reopen task-order screenshot;
- comment-view screenshot;
- export-success screenshot;
- SHA-256 for primary artifacts;
- exact software version, PLC family, date, and timezone;
- explicit no-hardware attestation; and
- remaining field commissioning checklist.

Do not hand over a screenshot alone. Do not hand over a generated source package alone. Do not hand over a native project without its source/audit trail.

## 19. A practical end-to-end checklist

### Research and plan

- [ ] Confirm repository, branch, commit, and dirty-worktree state.
- [ ] Identify current native project and known-good site baseline.
- [ ] Read backend/frontend/robot contracts and owner corrections.
- [ ] Inventory POU tree, task order, comments, monitor tables, and transports.
- [ ] Build address/ownership/writer/reset table.
- [ ] Write FSM/state/transition/timeout table.
- [ ] Identify physical-output sole writer.
- [ ] Mark field-only facts and fail-closed devices.

### Prepare

- [ ] Preserve/hash original `.isp` and `.bak`.
- [ ] Prepare reviewed program source/package.
- [ ] Prepare CRLF `.rcm`.
- [ ] Run static collision, writer, state, timer, and comment-coverage checks.
- [ ] Run offline scan/IL tests when meaningful.
- [ ] Choose preservation rebase or clean replacement deliberately.

### ISPSoft native work

- [ ] Confirm offline state and correct PLC family.
- [ ] Confirm exact project path/title.
- [ ] Capture starting POU tree/task state.
- [ ] Import/add replacement POUs.
- [ ] Verify exact POU names.
- [ ] Remove only verified superseded POUs.
- [ ] Assign exact cyclic order.
- [ ] Import device comments and inspect representative devices.
- [ ] Compile and record `errors/warnings/steps`.
- [ ] Save.
- [ ] Close.
- [ ] Reopen the same file.
- [ ] Recheck POU tree and cyclic order.
- [ ] Recompile and record the same result.
- [ ] Save again if modified.
- [ ] Export all intended programs.
- [ ] Confirm actual exported filename/size/time/hash.

### Independent closure

- [ ] Decode/re-import the native export.
- [ ] Confirm exact POU inventory.
- [ ] Confirm native network/comment counts.
- [ ] Compare executable network blocks.
- [ ] Confirm critical FSM states, fresh-feedback edges, timers, and output holds.
- [ ] Confirm no stale POU or forbidden device remains.
- [ ] Confirm every physical output has the intended sole writer.
- [ ] Confirm every used device and network is commented.
- [ ] Record accepted metadata-only normalization.
- [ ] Package evidence and list field-only gates.

## 20. Verified P14 results and remaining limits

The following results were actually achieved offline and provide the concrete evidence behind this handbook.

### PLC3 final DCIsoft-aware project

- 5 POUs in exact order: `LIMIT_SERVO_LINK`, `CSLAP_A_FSM`, `CSLAP_B_FSM`, `MAGAZINE_FSM`, `XY_LINK`.
- First and reopen compile: `0 errors`, `0 warnings`, `4,398 steps`.
- 278/278 native networks commented.
- 280 used devices covered by the RCM.
- Static architecture audit: 52 checks passed.
- Executable IL simulation: 12/12 passed.
- Native project SHA-256: `30D53BC5329BBFD79F160ECD6A6F3A584BBF5F04C5DEDCF5D30E59363F91EEB7`.
- ISPSoft export SHA-256: `9CE7EC5C8EBEC8A5C96811996C428F044E4DBC0E30F062666222BC0196C91352`.
- Not field commissioned; `M81` remains false until DCIsoft failure freshness and other commissioning evidence are proved.

### PLC2 DCIsoft extension

- 3 POUs, 28 native networks.
- First and reopen compile: `0 errors`, `0 warnings`, `197 steps`.
- 28/28 networks commented and 61 used devices covered.
- New `M40/M41` robot-clear inputs intentionally have no normal writer and stay false.
- Native project SHA-256: `5B9A45AEA2783BECDCF6681C2C8EAE1F18B66837A0E6C9551F89A444A50AAD8D`.
- ISPSoft export SHA-256: `0DBC3E1387B11F4295C7CE356B57430678064EE5F4FEEA832DDB38E6EA082163`.

### PLC1 proven-conveyor/P15 Laobao rebase

- Rebased on the actual site-proven 2022 conveyor project rather than the superseded clean-room candidate.
- 7 POUs in cyclic order: `CONVEYER_B`, `slipsheet_b`, `CONVEYER_A`, `slipsheet_a`, `Safety`, `LAOBAO`, `X_Y_LINKING`.
- First and reopen compile: `0 errors`, `0 warnings`, `816 steps`.
- Post-reopen export matched every POU body after normalizing only empty external-variable containers.
- Included consolidated comments, free old pallet-stack inputs, and `X77` Laobao trigger labeling.
- No PLC connection or live robot/sensor capture was performed.

### What remained open on 2026-08-29

- read-only confirmation of actual PLC1/PLC2 controller models;
- raw Modbus address and unit-ID mapping;
- DCIsoft table entry and disconnect/reconnect proof;
- heartbeat/watchdog decision for retained link values;
- independent A/B robot-clear source writers;
- sensor polarity and channel identity;
- stations 11/15 up/down direction;
- magazine route/work-present proofs;
- physical timer-base confirmation and cylinder travel observations;
- guarded Center Slap jogging and mechanical clearance;
- Laobao robot OT421/OT422 and capture-identity chain; and
- complete onsite commissioning/acceptance testing.

These open items do not invalidate the offline work. They define its honest boundary.

## Source trail

The most important checked-in P14 evidence is in `ClaraRobotics/p14-plc`:

- commit `4329e9e` — verified five-POU PLC3 project;
- commit `983861b` — double-slap P51/P52 correction;
- commit `8a11c85` — PLC1/PLC2 obsolete UDP cleanup and native verification;
- commit `3024a21` — PLC1 full-word Laobao telemetry candidate;
- commit `ca5a5d4` — rebase on the proven 2022 PLC1 conveyors and P15 Laobao source;
- commit `9168740` — legacy VACON and new inverter numbering documentation; and
- commit `d78ead6` — PLC2/PLC3 DCIsoft forwarding contract and final compile/export evidence.

Within that repository, start with:

- `plc3/PLC3/rev2-candidate/P14_PLC3_ISPSOFT_VERIFICATION.md`;
- `plc3/PLC3/rev2-candidate/P14_PLC3_OFFLINE_STRUCTURAL_AUDIT.md`;
- `plc3/PLC3/rev2-candidate/P14_PLC3_DETAILED_FSM_SPEC.md`;
- `docs/PLC1_PLC2_ISPSOFT_OFFLINE_VERIFICATION.md`;
- `plc1/PLC1/rev1-modbus-tcp-candidate/PLC1_PROVEN_REBASE_ISPSOFT_VERIFICATION.md`;
- `docs/PLC1_2022_PROVEN_CONVEYOR_REBASE_NOTEPAD.md`;
- `docs/PLC1_LAOBAO_ISPSOFT_OFFLINE_VERIFICATION.md`;
- `docs/P14_INVERTER_NUMBERING_AND_PLC_OWNERSHIP.md`; and
- `docs/P14_DCISOFT_FORWARDING_AND_SPARE_LINK_MAP.md`.

Historical Clara Hermes ISPSoft skills were also reviewed. They contain valuable VCL, focus, comment, typed-entry, and vision observations, but several are time-bound or contradictory. This handbook reconciles them by preferring the later P14 native compile/reopen/export evidence and by marking GUI/model observations as local rather than universal.
