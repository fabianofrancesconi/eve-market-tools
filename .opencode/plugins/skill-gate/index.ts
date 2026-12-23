// Repo-level enforcement of the standing skill mandate in CLAUDE.md:
// frontend-design, impeccable, and humanizer must be loaded before any
// user-facing work. The `context` hook runs on every agent-loop model call
// (tool-driven continuations included), so the mandate is restated every
// step instead of living only in CLAUDE.md, where long sessions can bury it.
//
// V2-only: the installed OpenCode uses the V2 plugin API (`Plugin.define` +
// `ctx.session.hook`). A V1 `server()` fallback is skipped because the V1
// system-transform hook shape cannot be verified against an installed V1 here.

import { Plugin } from "@opencode/plugin"

const SKILL_GATE =
  "Skill gate (project mandate): load the required skills with the skill tool " +
  "before doing user-facing work. Frontend work (HTML/CSS/JS, UI copy, tooltips, " +
  "empty states, error messages) requires all three: frontend-design, impeccable, " +
  "humanizer. Any prose that ships to end users, README or release notes included, " +
  "gets a humanizer pass. If a required skill is not loaded yet in this session, " +
  "load it before continuing."

export default Plugin.define({
  id: "skill-gate",
  async setup(ctx) {
    await ctx.session.hook("context", (event) => {
      event.system.push({ type: "text", text: SKILL_GATE })
    })
    console.log("[skill-gate] skill mandate active for every agent-loop call")
  },
})
