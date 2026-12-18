"""Open the published pages in a real browser. A script error leaves a page half empty without failing any other test."""

from __future__ import annotations

import functools
import html
import http.server
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest

DOCS = Path(__file__).resolve().parents[1] / "docs"
CHROME = next(
    (
        p
        for p in (
            shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chrome"), shutil.which("msedge"),
            r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        )
        if p and Path(p).exists()
    ),
    None,
)  # fmt: skip
GUIDES = sorted(p.name.removesuffix(".guide.json") for p in (DOCS / "guides").glob("*.guide.json"))

pytestmark = pytest.mark.skipif(CHROME is None, reason="needs Chrome, Chromium or Edge")


# Opens a guide in a frame, clicks "Expand Priority" and writes the trade links into the page.
HARNESS = """<!DOCTYPE html><iframe id=f width=1300 height=900></iframe><pre id=out></pre><script>
const f = document.getElementById("f"); f.src = "/?g=" + location.search.slice(1);
const t = setInterval(() => { const b = f.contentDocument && f.contentDocument.getElementById("btnEpToggle"); if (!b) return; clearInterval(t); b.click();
  document.getElementById("out").textContent = JSON.stringify([...f.contentDocument.querySelectorAll(".ep-row")].map(r =>
    [r.querySelector(".ep-row-slot").textContent, (r.querySelector("a.ep-trade-btn") || { href: null }).href])); }, 200);
</script>"""


# Puts markup into one field of a shared guide at a time, opens it, and clicks and hovers through everything.
ATTACK = r"""<!DOCTYPE html><iframe id=f width=1300 height=900></iframe><pre id=out></pre><script>
const EVIL = '"><b class=pwn>x</b>', sleep = ms => new Promise(r => setTimeout(r, ms));
const leaves = (v, path = [], out = []) => {
  if (v && typeof v === "object") Object.entries(v).forEach(([k, x]) => leaves(x, [...path, k], out)); else out.push(path);
  return out;
};
async function code(spec) {
  const s = new Blob([JSON.stringify(spec)]).stream().pipeThrough(new CompressionStream("deflate"));
  const bytes = new Uint8Array(await new Response(s).arrayBuffer());
  let bin = ""; for (const b of bytes) bin += String.fromCharCode(b);
  return "POE2VIEW1:" + btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
(async () => {
  const f = document.getElementById("f"), found = {}, opened = {};
  const base = (await (await fetch("/guides/" + location.search.slice(1) + ".guide.json")).json()).spec;
  const item = { n: "Doom", b: "Crone Knife", r: "rare", ilvl: 5, q: 5, req: 5, defs: ["a"], runes: ["a"], rmods: ["a"], imp: ["a"], mods: ["a"] };
  base.stages = base.stages.slice(0, 1);
  base.stages.forEach(st => {
    st.pob_code = "";
    st.attr_overrides = { 1: "S" };
    st.live_stats.view_gear = { slots: { "Weapon 1": item, "Weapon 1 Swap": item, Helmet: { ...item, r: "unique" } }, jewels: [{ ...item, nodeId: "1" }] };
  });
  const seen = new Set(), tries = [];
  for (const path of leaves(base)) {
    const name = path.map(p => /^\d+$/.test(p) ? "#" : p).join(".");
    if (/allocated_node_ids|allocation_order/.test(name) || seen.has(name)) continue;
    seen.add(name); tries.push([name, path]);
  }
  f.src = "/"; await new Promise(r => f.onload = r);
  for (const [name, path] of tries) {
    const spec = JSON.parse(JSON.stringify(base));
    let at = spec; path.slice(0, -1).forEach(p => at = at[p]);
    const last = path[path.length - 1];
    at[last] = (typeof at[last] === "string" ? at[last] : "") + EVIL;
    const d = f.contentDocument, mount = d.getElementById("guideMount");
    mount.innerHTML = "";
    f.contentWindow.location.hash = await code(spec);
    for (let i = 0; i < 100 && !(mount.innerHTML && d.getElementById("loadingBox").style.display === "none"); i++) await sleep(20);
    const look = () => { if (d.querySelector(".pwn")) found[name] = 1; };
    const all = (sel, kind) => d.querySelectorAll(sel).forEach(el => { el.dispatchEvent(new MouseEvent(kind, { bubbles: true })); look(); });
    look();
    opened[name] = !!d.querySelector(".sec-pill");
    f.contentWindow.open = () => null;
    for (const sel of ["#btnToggleAllSteps", "#epToggleHead", '[data-wset="2"]', ".notable-pill", '[data-sec="checklist"]', '[data-sec="all"]']) {
      const el = d.querySelector(sel); if (el) el.click(); look();
    }
    all("[data-item-tip]", "mouseenter"); all(".gem-socket", "mouseenter");
  }
  document.getElementById("out").textContent = JSON.stringify({ found: Object.keys(found), tried: tries.length, opened: Object.values(opened).filter(Boolean).length });
})();
</script>"""


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        page = {"/harness": HARNESS, "/attack": ATTACK}.get(self.path.split("?")[0])
        if page is None:
            return super().do_GET()
        body = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def site() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(DOCS)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def _dom(url: str, profile: Path, budget: int = 60000) -> str:
    # From an administrator window Chrome restarts itself as a normal user, and the output of that second process is lost.
    cmd = [str(CHROME), "--headless=new", "--disable-gpu", "--no-first-run", "--no-sandbox", "--do-not-de-elevate", f"--user-data-dir={profile}", f"--virtual-time-budget={budget}", "--dump-dom", url]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300).stdout


@pytest.mark.parametrize("slug", GUIDES)
def test_published_guide_renders(site: str, slug: str, tmp_path: Path) -> None:
    dom = _dom(f"{site}?g={slug}", tmp_path)
    assert re.search(r'id="gradeLetter"[^>]*>[SABCDF]', dom), "the last thing the page draws is missing"
    stages = json.loads((DOCS / "guides" / f"{slug}.guide.json").read_text(encoding="utf-8"))["spec"]["stages"]
    tabs = dom.split('id="stageTabs"', 1)[1].split("</div>", 1)[0]
    assert tabs.count("<button") == len(stages)


def test_front_page_lists_the_guides(site: str, tmp_path: Path) -> None:
    listed = json.loads((DOCS / "guides" / "index.json").read_text(encoding="utf-8"))
    dom = _dom(site, tmp_path)
    assert listed and all(f"g={g['slug']}" in dom or g["subtitle"][:30] in dom for g in listed)


def test_every_gear_row_gets_a_weighted_trade_search(site: str, tmp_path: Path) -> None:
    dom = _dom(f"{site}harness?shadow-assassin-poison-leveling", tmp_path)
    rows = json.loads(html.unescape(re.search(r'<pre id="out">(.*?)</pre>', dom, re.S).group(1)))  # type: ignore[union-attr]
    assert {"Bow", "Quiver"} <= {slot for slot, _ in rows}
    for slot, url in rows:
        query = json.loads(parse_qs(urlsplit(url).query)["q"][0])["query"]
        assert any(g["type"].startswith("weight") and g["filters"] for g in query["stats"]), f"{slot} searches by base only"


def test_a_row_for_another_kind_of_item_does_not_search_the_worn_one(tmp_path: Path) -> None:
    copy = tmp_path / "docs"
    shutil.copytree(DOCS, copy, ignore=shutil.ignore_patterns("assets"))
    path = copy / "guides" / "shadow-dagger-day1-ascendancy1.guide.json"
    guide = json.loads(path.read_text(encoding="utf-8"))
    for stage in guide["spec"]["stages"]:
        stage["gear_priorities"] = [{"slot": "Off-hand", "target_base": base, "priority_stats": []} for base in ("Antler Focus (Lv 10), if you drop the second dagger", "Focus", "Crone Knife (Lv 4)", "Dagger or Focus")]
    path.write_text(json.dumps(guide), encoding="utf-8")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(copy)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        dom = _dom(f"http://127.0.0.1:{server.server_address[1]}/harness?shadow-dagger-day1-ascendancy1", tmp_path / "profile")
    finally:
        server.shutdown()
    links = [link for _, link in json.loads(html.unescape(re.search(r'<pre id="out">(.*?)</pre>', dom, re.S).group(1)))]  # type: ignore[union-attr]
    assert links[:2] == [None, None] and all("weapon.dagger" in link for link in links[2:])


def test_text_in_a_shared_guide_cannot_become_page_markup(site: str, tmp_path: Path) -> None:
    dom = _dom(f"{site}attack?shadow-dagger-day1-ascendancy1", tmp_path, budget=3_000_000)
    result = json.loads(html.unescape(re.search(r'<pre id="out">(.*?)</pre>', dom, re.S).group(1)))  # type: ignore[union-attr]
    assert result["found"] == []
    assert result["tried"] > 100 and result["opened"] > result["tried"] * 0.9  # the guides really opened


def test_only_the_page_s_own_script_may_run() -> None:
    page = (DOCS / "index.html").read_text(encoding="utf-8")
    policy = re.search(r'Content-Security-Policy" content="([^"]+)"', page).group(1)  # type: ignore[union-attr]
    assert "default-src 'none'" in policy and re.search(r"script-src 'sha256-[^']+';", policy)
    assert not re.search(r"\son(?:error|load|click|change)=", page)
