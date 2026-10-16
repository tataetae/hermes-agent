---
name: ispsoft-offline-verification
description: Plan, edit, document, and verify offline Delta ISPSoft ladder projects with native compile, save/reopen persistence, program export, comment coverage, and source-level comparison. Use for recoverable ISPSoft work; never treat it as authorization to connect to or write a PLC.
---

# ISPSoft Offline Verification

Use a closed loop. Establish the control contract in text, make the change in a disposable offline project, and prove that the saved native project contains the intended logic. A successful compile is necessary but is not sufficient evidence.

## Safety boundary

- Stay offline unless the user separately and explicitly authorizes a controller connection.
- Never download, force, jog, run, or energize equipment merely to test a candidate.
- Preserve a recoverable native copy before replacing or deleting a POU.
- Treat input polarity, output direction, timer base, travel time, Modbus address transforms, DCIsoft disconnect behavior, and mechanical clearance as unproved until supported by field evidence.
- Describe an offline compile as project-integrity evidence, never as proof of actuator motion or machine safety.

## Before touching the GUI

1. Read the PLC repository, backend/frontend contracts, existing text exports, device-comment files, and known-good site project.
2. Write down POU ownership, cyclic scan order, state values, transition proofs, timers, communications words, reset ownership, and the sole writer for every physical output.
3. Separate the application data contract from the transport. Removing UDP/socket logic does not authorize deleting the words and direction comments used by DCIsoft or Modbus TCP.
4. Prefer a known-good site project when preserving proven machinery. Rebase readability and linking around it; do not rewrite working conveyor logic into a new FSM without a requirement.
5. Prepare importable program packages and device comments before GUI entry whenever practical. Direct ladder typing is a fallback for small, bounded edits, not the preferred way to enter hundreds of networks.

## Native closed-loop workflow

1. Capture the project path, PLC family, current POU tree, task assignments, compile state, and hashes before mutation.
2. Work in Windows Sandbox or another disposable offline copy when possible. Keep the original project recoverable.
3. Add and verify replacement POUs before removing stale POUs. Confirm the final tree by exact name.
4. Assign every cyclic POU under `Tasks > Cyclic Task` in the intended scan order. Program-tree order is not execution order. Error 1000 means the cyclic task has no assigned POU.
5. Import the current `.rcm` device comments. Verify CRLF line endings before import. Inspect representative application devices, physical inputs/outputs, safety words, communication words, and final output writers.
6. Compile and record exact errors, warnings, and objective-code step count.
7. Save the compiled project, close it, reopen the same file, recheck POU names and cyclic order, and compile again. Save again if compiling marks the project modified.
8. Export all intended programs from the reopened project. Confirm the actual output filename, size, timestamp, and hash; ISPSoft can truncate export names silently.
9. Decode or re-import the export when supported. Compare executable native network blocks, POU inventory, critical state transitions, timers, and physical writers. Do not require byte-for-byte equality when ISPSoft only normalized unused symbol metadata, ordering, blank containers, or line endings.
10. Deliver the native `.isp`, export package, program-text sources, `.rcm`, audits, hashes, and screenshots. List every remaining field-only gate.

## GUI operating discipline

- Observe before every meaningful action and verify immediately afterward. Never issue a chain of blind clicks.
- One desktop automation owner at a time. ISPSoft is a legacy VCL/MDI application with one shared cursor and fragile focus.
- Prefer keyboard navigation, type-ahead tree selection, native dialog controls, and programmatic window enumeration over remembered pixel coordinates.
- Clear modal and ghost dialogs before diagnosing dead clicks. A disabled main window means input is being intercepted.
- Close restored/cascaded editors, open one target POU, and maximize it. Use the Window menu as the authoritative list of open editors.
- Recalculate targets after adding comments, folding/unfolding, inserting/deleting a network, or opening the compile panel; the layout has changed.
- In a Sandbox, use mapped folders and native Browse dialogs. A host-visible file is not proof until its timestamp, size, hash, and content are checked.

## Ladder and comment rules

- Give every executable network a purpose comment and every referenced device a current, nonblank semantic comment.
- Keep network comments about intent and transition evidence. Keep device comments about ownership, physical meaning, polarity/direction when proved, and communication direction.
- Use American English and the owner's machine terminology. For P14, use `Center Slap`, not `Centre Slap`.
- Keep physical `X/Y` access in a dedicated linking POU when that is the project architecture. Application FSMs should operate on internal `M/D/T` devices, with one normal writer for each physical output.
- For state machines, state changes must require real evidence. A motion timer is a timeout/fault detector, not a substitute for a position-reached signal. A deliberate process-settling delay may be valid when its purpose is physical stabilization.
- When using typed ladder input, do not assume source/export syntax and keyboard-entry syntax are identical. ISPSoft may require plain decimal constants in typed entry and then export them with `K` prefixes. Prove the exact form in a disposable project.

## Evidence standard

Report these separately:

- static source/ownership audit;
- executable offline simulation, if present;
- first native compile;
- save/close/reopen compile;
- POU tree and cyclic task order after reopen;
- device-comment inspection and coverage;
- native export inventory and source comparison;
- artifact hashes; and
- field commissioning gates.

For the complete Clara workstation lessons, including ISPSoft formats, VCL failure modes, direct typing, comments, Windows Sandbox handling, P14 PLC1/2/3 findings, DCIsoft boundaries, and multimodal-model conclusions, read [references/clara-ispsoft-handbook.md](references/clara-ispsoft-handbook.md).
