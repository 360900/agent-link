// agent-link's opencode plugin, TUI part. agent-link (the MCP server) installs and updates it.
// Every few seconds it writes which sessions this terminal has open (tabs, or the one shown) to a
// small file in agent-link's state folder, so an agent leaves the hub once its session is closed.
import fs from "node:fs"
import path from "node:path"

const DIR = "__AGENT_LINK_VIEWERS__"
const EVERY_MS = 5000

export default {
  id: "agent-link",
  setup(context) {
    const file = path.join(DIR, `tui-${process.pid}.json`)
    const open = () => {
      const roots = []
      try {
        if (context.ui.tabs.enabled()) roots.push(...context.ui.tabs.list().map((tab) => tab.sessionID))
        const route = context.ui.router.current()
        if (route.type === "session") roots.push(route.sessionID)
      } catch {}
      const ids = new Set(roots)
      for (const root of roots) {
        try {
          for (const id of context.data.session.family(root)) ids.add(id)
        } catch {}
      }
      return [...ids]
    }
    const beat = () => {
      try {
        fs.mkdirSync(DIR, { recursive: true })
        fs.writeFileSync(`${file}.tmp`, JSON.stringify({ t: Date.now(), sessions: open() }))
        fs.renameSync(`${file}.tmp`, file)
      } catch {}
    }
    beat()
    const timer = setInterval(beat, EVERY_MS)
    return () => {
      clearInterval(timer)
      try {
        fs.unlinkSync(file)
      } catch {}
    }
  },
}
