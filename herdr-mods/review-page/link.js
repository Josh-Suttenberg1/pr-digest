// Cmd-clicking a rendered review-draft page (~/avetta/pr-digest/output/drafts-html/<name>.html,
// the links bin/review-batch prints) shows the draft it was rendered from,
// ~/avetta/JoshWorkspace/code_reviews/<name>.md, as formatted Markdown in the file-viewer pane
// beside the terminal. It starts no Claude session (the review-draft mod does that for a click
// on the .md itself). The viewer's own logic applies: a tab that already shows a viewer is
// retargeted through the shared "file-viewer.open" request instead of splitting another pane.
import { panes, run, setShared, readTextFile, home } from "herdr";

export async function handleLink(click) {
  const { link, source } = click;
  if (link.kind !== "file" || !link.path || source.machine) return "pass";

  const stem = link.path.split("/").pop().replace(/\.html?$/i, "");
  const draft = `${home()}/avetta/JoshWorkspace/code_reviews/${stem}.md`;
  // No draft behind the page: let the next handler (file-viewer) show the page's source.
  const text = await readTextFile(draft).catch(() => null);
  if (text === null) return "pass";

  const request = { file: draft, line: null, tab: source.tab, seq: `${Date.now()}-${Math.random()}` };
  const viewer = panes().find((p) => p.mod === "file-viewer" && p.tab === source.tab);
  if (viewer) {
    setShared("file-viewer.open", request);
    return "handled";
  }

  const props = { file: draft, line: null, tab: source.tab };
  if (source.pane) run("pane.split", { pane: source.pane, direction: "right", mod: "file-viewer", props });
  else run("tab.new", { mod: "file-viewer", props, name: `${stem}.md` });
  return "handled";
}
