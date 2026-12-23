# Herdr attention-first order — OMW-HERDR-ORDER

## LOCKED (Fred, 2026-10-08). Do not change without him.

> "projects that need attn OR just finished running should sort to the top.
> Attn needed at the top and just finished sort just under attn needed.
> Lock that in, we have had to fix this several times."
> Same night, on the next screenshot: "The green should be above the idle
> projects correct?"

The list reads top to bottom in **light order**, the same priority Herdr uses
for its own lights (`workspace/aggregate.rs`):

1. **Red, needs attention** (blocked), newest first.
2. **Teal check, just finished** (done: finished and not looked at yet), most
   recent finish first by Herdr's `completion_seq` from `agent.list`.
3. **Green, working**, in existing order.
4. **Hollow ring, idle** (finished and already seen, or waiting), most recent
   finish first; no completion number sits last.
5. **Dim, no agent**, in existing order.

Opening a finished project moves it below active work. With the optional
action icons, its check stays bright even after it leaves the unseen queue.

`test_status_lights.LockedContractTest` pins every rule above. If you change the
sorter and one of those tests fails, the change is wrong, not the test.

History of the drift: 09-19 Fred asked for solid lights above hollow; a 09-26
Codex round put viewed idle above working; 10-08 restored light order (Fred's
second identical complaint) and added newest-first within red, teal and hollow.
The 09-26 engine had also never been committed until 10-08.

## How it works

`status_lights.py` reads `workspace.list` and `agent.list` under a per-session
lock and moves the whole list in one `workspace.move_block`. Status, focus,
create and close hooks trigger it; the `sweep` action runs it on demand
(`herdr plugin action invoke pi.attention-spaces.sweep`). Recent Spaces must
stay disabled.

Gus additionally runs an SSH bridge that feeds `vic:` projects into the same list. The bridge
lives outside this repository.

Vic runs the same `status_lights.py` under its older plugin ID
`pi.attention-first` in `~/Projects/herdr-attention-first`. Update both hosts
together and compare sha256.

## Optional pinned projects & visual break

Drop a `pinned.json` file in the plugin config directory
(`~/.config/herdr/plugins/config/pi.attention-spaces/pinned.json`):

```json
{
  "pinned": ["Project A", "Project B"],
  "break_text": "──────────────────────"
}
```

Pinned workspaces stay locked at the top in alphabetical order
regardless of status (matched by `workspace_id` or case-insensitive label;
missing names are skipped). Everything below them sorts in light order. The
plugin sets a `$pin_break` metadata token on the last matched pinned workspace
so `[ui.sidebar.spaces]` in `config.toml` can render a divider row directly
below the pinned block without adding a dummy workspace.

## Large sidebar icons

Set `"action_icons": true` in the plugin's `pinned.json`. Use
`$project_title` on its own line for a bold title with a two-column
status icon. Branches line up with the project name. Periods and middle
dots appear as spaces in this view. Workspace names and pins stay intact.
Keep `$pin_break` to separate pinned projects. Leave `$pin` out of the
rows to hide stars while retaining the pin metadata for other tools.

```toml
[ui.sidebar.spaces]
rows = [
  [{ token = "$project_title", bold = true, dim = false }],
  [{ token = "branch", fg = "#8593ab", bold = false }, "git_status"],
  ["$pin_break"],
]

[ui.sidebar.agents]
rows = [[{ token = "$project_title", bold = true, dim = false }], ["agent", "tab"]]
```

🆘 means the agent needs input and ⏳ means it's working. 🆕 marks a
finished result waiting for review. Opening the finished pane changes
its icon to ✅. A pause mark indicates an idle agent with no completion.
`>` marks a terminal without a detected agent. 🚫 marks a tab where
Herdr could not restore any panes. A viewed completion keeps
its check only while its completion sequence matches the current state.

Spaces follows each project's selected tab. With action icons enabled,
one `pane.list` snapshot identifies terminals and failed restores, and
clears old badges when agents exit. In a split, requests for help and
running tasks take priority over results. Agents shows each agent's own
icon, including results on background tabs. Sorting and the optional
`--hud` still consider the whole project. The HUD counts only unseen
finishes and refreshes missed icons and titles.

Enable the plugin on each server before switching to
this layout. To keep Herdr's native labels, use `["$action_icon", "workspace"]`
instead of the title row.

### Scheduled Codex checks

Set `"codex_wait_icon": true` alongside `"action_icons": true` to show
💤 when Codex displays its live “Waiting for next check” timer. This
setting defaults to off. When enabled, the plugin checks the last 16
lines of each working Codex pane locally. It discards the text after
matching and stores only the icon and project title in Herdr.

An active sibling on the selected tab keeps ⏳ and a request for help keeps
🆘. The HUD counts each waiting project once. Keep `--hud` enabled to
refresh the icon when a timer starts or ends between Herdr events.
The underlying turn, completion history, pins and sort order stay intact.

## Weekly subscription pace

The `--hud` command shows Codex, Grok and Claude separately in the tab bar.
Each figure is the percentage of that provider's week elapsed minus the
percentage of quota used. Halfway through a week, using 40% gives `+10%`
and using 60% gives `-10%`. Each provider has its own reset time.

The command reads local Codex session limits, Grok billing snapshots, Claude
status line data and optional Shepr samples. The newest valid weekly reading
wins for each provider. A `~` marks a reading over 24 hours old. A `?` means
no valid reading for the current week. The HUD makes no provider API calls.

Run `python3 -m unittest discover` to check the plugin.
